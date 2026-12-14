"""Bloco — estado do firmware: rodando ou travado, onde, falhas e causa do reset.

1. Registradores de falha do SCB (CFSR/HFSR/MMFAR/BFAR), lidos sem parar o núcleo.
2. Amostras do PC pelo DWT_PCSR (sem parar): em que funções o firmware está.
3. Opcional: para o núcleo por instantes, lê registradores e, se estiver num
   handler de falha, a pilha de exceção — o PC empilhado vira função:linha.
4. Causa do último reset pelo RCC (nomes do SVD).
"""

from collections import Counter

from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table, target_skip
from core.firmware.context import can_halt
from core.firmware.fault import (
    describe_frame,
    exception_name,
    read_core_state,
    read_fault_status,
    reset_causes,
    trap_kind,
)
from core.firmware.profiler import enable_dwt, restore_dwt, sample_pcs
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Choice, Int, Text


class FirmwareEstado(BuiltinTest):
    """Mostra se o firmware roda, onde está, falhas registradas e causa do reset."""

    name        = "Firmware — Estado (execução, falhas, reset)"
    category    = "Firmware"
    description = ("Verifica se o firmware está rodando, em que funções o núcleo está, se "
                   "houve HardFault/BusFault/UsageFault (com causa decodificada e a linha do "
                   "código onde aconteceu) e qual foi a causa do último reset.")
    params = {
        "elf":       Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "esperado":  Choice("Aprovar quando", ("rodando sem falha", "sempre (só registrar)"),
                            "rodando sem falha"),
        "parar":     Bool("Parar o núcleo por instantes para ler registradores", True,
                          help="Necessário para localizar a falha (pilha de exceção). "
                               "Interfere no tempo real do firmware por alguns ms."),
        "amostras_pc": Int("Amostras do PC (sem parar)", 64, minimum=0, maximum=10_000),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        try:
            image = load_firmware(p.elf, required=False)
        except ValueError as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)
        if motivo := target_skip(mem, "cortexm-scb"):
            return self._skip(motivo)
        tabelas = []

        fs = read_fault_status(mem)
        tabelas.append(table("Registradores de falha (SCB)", ["Registrador", "Valor", "Leitura"],
                             [["CFSR", f"0x{fs.cfsr:08X}", fs.summary()],
                              ["HFSR", f"0x{fs.hfsr:08X}", ""],
                              ["MMFAR", f"0x{fs.mmfar:08X}", "válido" if fs.cfsr >> 7 & 1 else ""],
                              ["BFAR", f"0x{fs.bfar:08X}", "válido" if fs.cfsr >> 15 & 1 else ""]],
                             [14, 16, 70]))
        if fs.flags:
            tabelas.append(table("Falhas registradas", ["Flag", "Significado"],
                                 [list(f) for f in fs.flags], [18, 82]))

        halted = bool(mem.is_halted()) if hasattr(mem, "is_halted") else False
        onde = Counter()
        if p.amostras_pc and not halted:
            demcr = enable_dwt(mem)
            try:
                pcs = sample_pcs(mem, p.amostras_pc)
            finally:
                restore_dwt(mem, demcr)
            for pc in pcs:
                if pc is None:
                    continue
                f = image.function_at(pc) if image else None
                onde[f[0] if f else f"0x{pc:08X}"] += 1
            validas = sum(onde.values())
            if validas:
                tabelas.append(table(f"Onde o núcleo estava ({validas} amostras do PC, sem parar)",
                                     ["Função", "Amostras", "%"],
                                     [[k, n, f"{100 * n / validas:.1f}"]
                                      for k, n in onde.most_common(10)], [60, 20, 20]))

        state = None
        if p.parar and can_halt(mem):
            state = read_core_state(mem)
            regs = state.regs
            tabelas.append(table("Registradores do núcleo",
                                 ["Registrador", "Valor", "Onde"],
                                 [[k, f"0x{regs[k]:08X}",
                                   image.where(regs[k]) if image and k in ("PC", "LR") else ""]
                                  for k in ("PC", "LR", "SP", "MSP", "PSP", "xPSR")],
                                 [16, 18, 66]))
            if state.frame:
                tabelas.append(table(f"Pilha da exceção ({state.frame_note})",
                                     ["Registrador", "Valor", "Onde"],
                                     describe_frame(image, state.frame), [16, 18, 66]))

        causas = reset_causes(pal)
        if causas is not None:
            tabelas.append(table("Causa do último reset (RCC)", ["Flag"],
                                 [[c] for c in causas] or [["nenhuma flag ligada"]]))
        self.audit["tabelas"] = tabelas

        # ── Veredito ─────────────────────────────────────────────────────
        partes = []
        if state is not None:
            exc = exception_name(state.exception)
            local = image.where(state.pc) if image else f"0x{state.pc:08X}"
            partes.append(f"{'parado' if state.halted_before else 'rodando'} em {local} ({exc})")
            if state.in_fault and state.frame:
                pc_f = state.frame["PC"]
                onde_f = image.where(pc_f) if image else f"0x{pc_f:08X}"
                partes.append(f"{exc} causada em {onde_f}: {fs.summary()}")
                if fs.cfsr >> 16 & 1 and (trap := trap_kind(mem, pc_f)):
                    partes.append(trap)
        elif onde:
            partes.append(f"rodando; mais em {onde.most_common(1)[0][0]}")
        else:
            partes.append("parado" if halted else "sem amostras do PC")
        if causas:
            partes.append("reset: " + ", ".join(c.split(" ")[0] for c in causas))
        msg = "; ".join(partes)

        em_falha = fs.any or (state is not None and state.in_fault)
        parado = state.halted_before if state is not None else halted
        if p.esperado.startswith("rodando") and (em_falha or parado):
            motivo = "falha registrada" if em_falha else "núcleo parado"
            return self._fail(f"{motivo}: {msg}")
        return self._pass(msg)
