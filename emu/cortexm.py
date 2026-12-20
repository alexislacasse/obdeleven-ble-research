"""
cortexm.py — a minimal Cortex-M system model on top of Unicorn.

Unicorn executes Thumb code but does not model the NVIC, exception entry or
exception return of M-profile cores. This module adds exactly that:

  * a register file for memory-mapped peripherals, with per-chip behaviour
    supplied by subclasses through periph_read / periph_write;
  * the System Control Space (SysTick, NVIC enable/pending, VTOR, AIRCR reset);
  * exception entry (8-word frame, EXC_RETURN, stack alignment) and exception
    return, honouring PRIMASK; priorities from NVIC_IPR / SHPR decide which
    pending exception is taken, a higher-priority one preempts a running
    handler (nesting), and pending ones tail-chain on return.

One call to step() runs a slice of instructions, delivers at most one pending
exception and lets the subclass update its peripherals (service()). Subclasses
make one step equal to one SysTick period, so a step is ~1 ms of device time.
"""
from __future__ import annotations

import struct
from collections import defaultdict, deque

from unicorn import (Uc, UC_ARCH_ARM, UC_MODE_THUMB, UC_MODE_MCLASS,
                     UC_HOOK_CODE, UC_HOOK_MEM_UNMAPPED, UcError)
from unicorn.arm_const import (UC_ARM_REG_SP, UC_ARM_REG_PC, UC_ARM_REG_LR,
                               UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2,
                               UC_ARM_REG_R3, UC_ARM_REG_R12, UC_ARM_REG_XPSR,
                               UC_ARM_REG_PRIMASK)

SCS, SCS_SZ = 0xE0000000, 0x100000
EXC_RET_PAGE = 0xFFFFF000


class SystemReset(Exception):
    """The firmware asked for a reset (SCB AIRCR.SYSRESETREQ)."""


class CortexM:
    CPUID = 0x411FC231

    def __init__(self, verbose: bool = False):
        self.verbose = verbose
        self.uc = uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        self.regs: dict[int, int] = defaultdict(int)
        self.touched: dict[int, list] = {}
        self.pending: set[int] = set()
        self.active: list[int] = []
        self.enabled_irq: set[int] = set()
        self.ticks = 0
        self.trace = deque(maxlen=32)
        uc.mem_map(EXC_RET_PAGE, 0x1000)
        uc.mem_write(EXC_RET_PAGE, b"\x00\xbf" * 0x800)
        uc.mmio_map(SCS, SCS_SZ, self._s_read, None, self._s_write, None)
        uc.hook_add(UC_HOOK_CODE, self._exc_return, begin=EXC_RET_PAGE,
                    end=EXC_RET_PAGE + 0xFFF)
        uc.hook_add(UC_HOOK_MEM_UNMAPPED, self._unmapped)
        self.vtor = 0
        self.prio: dict[int, int] = {}       # byte address -> priority byte

    # ------------------------------------------------------------ helpers
    def map_periph(self, base: int, size: int):
        """Route [base, base+size) through periph_read / periph_write."""
        def rd(uc, off, sz, _):
            a = base + off
            v = self.periph_read(a, sz)
            self._note("R", a, v)
            return v & ((1 << (8 * sz)) - 1)

        def wr(uc, off, sz, value, _):
            a = base + off
            self._note("W", a, value)
            self.periph_write(a, value, sz)
        self.uc.mmio_map(base, size, rd, None, wr, None)

    def boot(self, vector_table: int):
        sp, pc = struct.unpack("<2I", self.uc.mem_read(vector_table, 8))
        self.vtor = vector_table
        self.uc.reg_write(UC_ARM_REG_SP, sp)
        self.uc.reg_write(UC_ARM_REG_PC, pc | 1)

    def _note(self, kind, addr, val):
        if addr not in self.touched:
            self.touched[addr] = [kind, val]
            if self.verbose:
                print(f"  [{kind}] 0x{addr:08X} = 0x{val:08X}  pc=0x{self.pc():08X}")

    def pc(self) -> int:
        return self.uc.reg_read(UC_ARM_REG_PC)

    def read32(self, addr: int) -> int:
        return struct.unpack("<I", self.uc.mem_read(addr, 4))[0]

    # subclass hooks
    def periph_read(self, addr: int, size: int) -> int:
        return self.regs[addr]

    def periph_write(self, addr: int, value: int, size: int):
        self.regs[addr] = value

    def service(self):
        pass

    # ------------------------------------------------------ system control
    def _s_read(self, uc, off, size, _):
        addr = SCS + off
        if addr == 0xE000E010:                     # SYST_CSR: COUNTFLAG
            return self.regs[addr] | 0x10000
        if addr == 0xE000ED00:
            return self.CPUID
        if addr == 0xE000ED08:
            return self.vtor
        if 0xE000E200 <= addr < 0xE000E220:        # NVIC_ISPR
            n = (addr - 0xE000E200) * 8
            return sum(1 << b for b in range(32) if 16 + n + b in self.pending)
        return self.regs[addr]

    def _s_write(self, uc, off, size, value, _):
        addr = SCS + off
        self.regs[addr] = value
        if 0xE000E400 <= addr < 0xE000E500 or 0xE000ED18 <= addr < 0xE000ED24:
            for i in range(size):                      # NVIC_IPR / SHPR: byte lanes
                self.prio[addr + i] = (value >> (8 * i)) & 0xFF
        if addr == 0xE000ED08:
            self.vtor = value
        elif 0xE000E100 <= addr < 0xE000E120:      # ISER
            n = (addr - 0xE000E100) * 8
            self.enabled_irq |= {n + b for b in range(32) if value >> b & 1}
        elif 0xE000E180 <= addr < 0xE000E1A0:      # ICER
            n = (addr - 0xE000E180) * 8
            self.enabled_irq -= {n + b for b in range(32) if value >> b & 1}
        elif 0xE000E200 <= addr < 0xE000E220:      # ISPR
            n = (addr - 0xE000E200) * 8
            self.pending |= {16 + n + b for b in range(32) if value >> b & 1}
        elif 0xE000E280 <= addr < 0xE000E2A0:      # ICPR
            n = (addr - 0xE000E280) * 8
            self.pending -= {16 + n + b for b in range(32) if value >> b & 1}
        elif addr == 0xE000ED04:                   # ICSR: PENDSVSET / PENDSTSET
            if value & (1 << 28):
                self.pending.add(14)
            if value & (1 << 26):
                self.pending.add(15)
        elif addr == 0xE000ED0C and (value & 0xFFFF0004) == 0x05FA0004:
            raise SystemReset()

    # ---------------------------------------------------------- exceptions
    def raise_irq(self, irq: int):
        self.pending.add(16 + irq)

    def priority(self, exc: int) -> int:
        if exc >= 16:
            return self.prio.get(0xE000E400 + exc - 16, 0)
        return self.prio.get({15: 0xE000ED23, 14: 0xE000ED22, 11: 0xE000ED1F}.get(exc, 0), 0) \
            if exc in (11, 14, 15) else -1

    def _deliverable(self):
        """Highest-priority pending exception that may preempt what is running."""
        if self.uc.reg_read(UC_ARM_REG_PRIMASK) & 1:
            return None
        current = min((self.priority(a) for a in self.active), default=256)
        best = None
        for exc in sorted(self.pending):
            if exc >= 16 and (exc - 16) not in self.enabled_irq:
                continue
            if exc == 15 and not (self.regs[0xE000E010] & 2):
                continue
            p = self.priority(exc)
            if p < current and (best is None or p < self.priority(best)):
                best = exc
        return best

    def take_exception(self, exc: int):
        uc = self.uc
        sp = uc.reg_read(UC_ARM_REG_SP)
        pc = uc.reg_read(UC_ARM_REG_PC)
        xpsr = uc.reg_read(UC_ARM_REG_XPSR) | (1 << 24)
        frame = [uc.reg_read(r) for r in (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2,
                                           UC_ARM_REG_R3, UC_ARM_REG_R12, UC_ARM_REG_LR)]
        frame += [pc & ~1, xpsr]
        align = (sp - 32) & 4
        sp = sp - 32 - align
        if align:
            frame[7] |= 1 << 9
        uc.mem_write(sp, struct.pack("<8I", *frame))
        uc.reg_write(UC_ARM_REG_SP, sp)
        handler = self.read32(self.vtor + 4 * exc)
        if handler == 0:
            raise RuntimeError(f"no vector for exception {exc} (vtor=0x{self.vtor:08X})")
        uc.reg_write(UC_ARM_REG_LR, 0xFFFFFFF1 if self.active else 0xFFFFFFF9)
        uc.reg_write(UC_ARM_REG_PC, handler | 1)
        self.pending.discard(exc)
        self.active.append(exc)
        self.trace.append(("IN", exc, pc, sp))

    def _exc_return(self, uc, address, size, _):
        sp = uc.reg_read(UC_ARM_REG_SP)
        r0, r1, r2, r3, r12, lr, pc, xpsr = struct.unpack("<8I", uc.mem_read(sp, 32))
        for reg, v in zip((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3,
                           UC_ARM_REG_R12, UC_ARM_REG_LR), (r0, r1, r2, r3, r12, lr)):
            uc.reg_write(reg, v)
        uc.reg_write(UC_ARM_REG_SP, sp + 32 + (4 if xpsr & (1 << 9) else 0))
        uc.reg_write(UC_ARM_REG_XPSR, xpsr)
        uc.reg_write(UC_ARM_REG_PC, pc | 1)
        self.trace.append(("OUT", self.active[-1] if self.active else None, pc, sp))
        if self.active:
            self.active.pop()

    def _unmapped(self, uc, access, addr, size, value, _):
        print(f"!! unmapped access 0x{addr:08X} at pc=0x{self.pc():08X}")
        return False

    # ------------------------------------------------------------------ run
    def step(self, n: int = 20000):
        exc = self._deliverable()
        if exc is not None:
            self.take_exception(exc)
        for _ in range(64):
            try:
                self.uc.emu_start(self.pc() | 1, 0xFFFFFFFF, count=n)
                break
            except SystemReset:
                raise
            except UcError:
                if (self.pc() & ~1) >= 0xFFFFFFF0:   # EXC_RETURN reached
                    self._exc_return(self.uc, 0, 0, None)
                    exc = self._deliverable()        # tail-chain
                    if exc is not None:
                        self.take_exception(exc)
                    continue
                raise
        self.ticks += 1
        if self.regs[0xE000E010] & 1:                # SysTick enabled
            self.pending.add(15)
        self.service()
