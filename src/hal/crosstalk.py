"""Diafonia (crosstalk) entre pinos/trilhas, sem firmware.

Um pino agressor oscila numa frequência conhecida; os demais pinos ficam como
entradas com pull fraco (interno) e são vigiados pelo EXTI. Se o acoplamento
pela trilha, conector ou encapsulamento levar uma vítima a cruzar o limiar
lógico, a borda marca a pendência da linha EXTI (CPUPR1).

Por que EXTI: o detector de borda da linha EXTI é assíncrono e "trava" a
pendência; o debugger só lê depois. A taxa de leitura pelo SWD (kHz) não limita
a detecção de pulsos curtos. Cada linha EXTI n observa um único pino de número
n (SYSCFG.EXTICRx escolhe a porta), por isso as vítimas são varridas em grupos
de até 16 pinos com números distintos (ExtiScanner.groups).

Agressores (todos com .prepare(f) → frequência real ou None, .start(), .stop()):

    TimerAggressor  canal de timer em PWM 50 %: f = f_tim / ((PSC+1)(ARR+1)),
                    no máximo f_tim / 2 (ex.: 100 MHz com timer a 200 MHz)
    McoAggressor    saída de clock MCO1 (PA8) / MCO2 (PC9): fonte / prescaler
                    (MCO2 = SYSCLK/2 = 200 MHz com SYSCLK de 400 MHz)
    CpuAggressor    laço na SRAM escrevendo no BSRR (serve a qualquer pino); a
                    frequência é medida: voltas do laço (r3) / ciclos do DWT

Limite físico: o pad de GPIO tem frequência máxima de comutação (DS12117,
"I/O AC characteristics"); acima dela o sinal no pino sai atenuado. O teste
registra a frequência programada e a fonte, não a amplitude no pino (isso pede
osciloscópio). Detecção é digital: só acoplamentos que cruzam o limiar lógico.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

from hal.common import enable_clock, has_register, set_af, set_output
from hal.tim import PwmChannel

log = logging.getLogger("hal.crosstalk")

_PIN_RE = re.compile(r"P([A-K])(\d{1,2})$")
PORT_REGS = ("MODER", "OTYPER", "OSPEEDR", "PUPDR", "ODR", "AFRL", "AFRH")
SPEED_VERY_HIGH = 3


def parse_pin(name: str) -> tuple[str, int]:
    """"PA8" → ("GPIOA", 8)."""
    m = _PIN_RE.match(name.strip().upper())
    if not m:
        raise ValueError(f"pino inválido: '{name}' (use PA0, PB12...)")
    return f"GPIO{m.group(1)}", int(m.group(2))


def pin_name(port: str, pin: int) -> str:
    return f"P{port.removeprefix('GPIO')}{pin}"


# ── Estado salvo / restaurado ────────────────────────────────────────────────

class GpioBackup:
    """Salva os registradores de configuração das portas e os ENR do RCC usados."""

    RCC_ENR = ("AHB4ENR", "APB1LENR", "APB1HENR", "APB2ENR", "APB4ENR")

    def __init__(self, pal, ports: list[str]) -> None:
        self.pal, self.ports = pal, sorted(set(ports))
        self.rcc = {r: pal.read_reg("RCC", r) for r in self.RCC_ENR if has_register(pal, "RCC", r)}
        for port in self.ports:
            enable_clock(pal, port)
        self.regs = {(port, r): pal.read_reg(port, r) for port in self.ports for r in PORT_REGS}

    def restore(self) -> None:
        p = self.pal
        for port in self.ports:                    # MODER por último: sem glitch de AF
            for r in PORT_REGS:
                if r != "MODER":
                    p.write_reg(port, r, self.regs[(port, r)])
            p.write_reg(port, "MODER", self.regs[(port, "MODER")])
        for r, v in self.rcc.items():
            p.write_reg("RCC", r, v)
        log.info("portas %s e clocks do RCC restaurados", ", ".join(self.ports))


def set_inputs(pal, pins: list[tuple[str, int]], pull: str) -> None:
    """Todos os pinos como entrada com pull ('pull-down' / 'pull-up'), por porta."""
    code = {"pull-up": 1, "pull-down": 2, "nenhum": 0}[pull]
    by_port: dict[str, list[int]] = {}
    for port, pin in pins:
        by_port.setdefault(port, []).append(pin)
    for port, nums in by_port.items():
        mask = sum(3 << 2 * n for n in nums)
        pupd = sum(code << 2 * n for n in nums)
        pal.write_reg(port, "PUPDR", pal.read_reg(port, "PUPDR") & ~mask | pupd)
        pal.write_reg(port, "MODER", pal.read_reg(port, "MODER") & ~mask)


# ── Vítimas: EXTI ─────────────────────────────────────────────────────────────

class ExtiScanner:
    """Arma as 16 linhas EXTI num grupo de vítimas e lê quais tiveram borda."""

    def __init__(self, pal) -> None:
        if not has_register(pal, "EXTI", "CPUPR1"):
            raise RuntimeError("diafonia por EXTI implementada para o STM32H7 (EXTI_CPUPR1)")
        self.pal = pal
        enable_clock(pal, "SYSCFG")
        self.saved = {("SYSCFG", f"EXTICR{i}"): pal.read_reg("SYSCFG", f"EXTICR{i}")
                      for i in range(1, 5)}
        self.saved.update({("EXTI", r): pal.read_reg("EXTI", r)
                           for r in ("RTSR1", "FTSR1", "CPUIMR1")})

    @staticmethod
    def groups(victims: list[tuple[str, int]]) -> list[dict[int, str]]:
        """Divide as vítimas em grupos {linha: porta}, uma porta por linha EXTI."""
        by_line: dict[int, list[str]] = {}
        for port, pin in sorted(victims):
            by_line.setdefault(pin, []).append(port)
        n = max((len(v) for v in by_line.values()), default=0)
        return [{line: ports[k] for line, ports in by_line.items() if k < len(ports)}
                for k in range(n)]

    def arm(self, group: dict[int, str]) -> int:
        """Seleciona as portas, habilita subida+descida nas linhas e limpa pendências."""
        p = self.pal
        cr = [p.read_reg("SYSCFG", f"EXTICR{i}") for i in range(1, 5)]
        for line, port in group.items():
            idx = ord(port[-1]) - ord("A")
            sh = 4 * (line % 4)
            cr[line // 4] = cr[line // 4] & ~(0xF << sh) | idx << sh
        for i, v in enumerate(cr, 1):
            p.write_reg("SYSCFG", f"EXTICR{i}", v)
        mask = sum(1 << line for line in group)
        for r in ("RTSR1", "FTSR1", "CPUIMR1"):
            p.write_reg("EXTI", r, p.read_reg("EXTI", r) & ~0xFFFF | mask)
        self.clear(mask)
        return mask

    def clear(self, mask: int) -> None:
        self.pal.write_reg("EXTI", "CPUPR1", mask)          # escrever 1 limpa

    def pending(self, group: dict[int, str], mask: int) -> list[tuple[str, int]]:
        pr = self.pal.read_reg("EXTI", "CPUPR1") & mask
        return [(port, line) for line, port in group.items() if pr >> line & 1]

    def restore(self) -> None:
        p = self.pal
        for r in ("CPUIMR1", "RTSR1", "FTSR1"):
            p.write_reg("EXTI", r, self.saved[("EXTI", r)])
        p.write_reg("EXTI", "CPUPR1", 0xFFFF)
        for i in range(1, 5):
            p.write_reg("SYSCFG", f"EXTICR{i}", self.saved[("SYSCFG", f"EXTICR{i}")])


# ── Agressores ────────────────────────────────────────────────────────────────

@dataclass
class Plan:
    """Frequência pedida → como foi gerada."""

    requested: float
    actual:    float | None          # None = não atingível com esta fonte
    method:    str                   # "TIM1_CH1", "MCO2 SYSCLK/2", "CPU"
    note:      str = ""


class TimerAggressor:
    """Canal de timer em PWM 50 % (hal.tim.PwmChannel)."""

    def __init__(self, pal, port: str, pin: int, timer: str, channel: int, af: int,
                 f_tim: float) -> None:
        self.pal, self.port, self.pin, self.af = pal, port, pin, af
        self.timer, self.channel = timer, channel
        self.pwm = PwmChannel(pal, timer, channel, f_tim)
        self.method = f"{timer}_CH{channel}"
        self.f_max = f_tim / 2

    def prepare(self, freq: float) -> Plan:
        if freq > self.f_max * 1.001:
            return Plan(freq, None, self.method, f"acima de f_tim/2 = {self.f_max / 1e6:g} MHz")
        set_af(self.pal, self.port, self.pin, self.af, speed=SPEED_VERY_HIGH)
        st = self.pwm.generate(freq, 0.5 / freq)
        self.stop()
        return Plan(freq, st.freq_hz, self.method)

    def start(self) -> None:
        self.pal.write_reg(self.timer, "CR1", self.pal.read_reg(self.timer, "CR1") | 1)

    def stop(self) -> None:
        self.pal.write_reg(self.timer, "CR1", self.pal.read_reg(self.timer, "CR1") & ~1)

    def release(self) -> None:
        self.pwm.restore()


# MCO (RM0433 §8.7.6 RCC_CFGR): fontes e prescaler 1..15
_MCO = {
    1: {"pin": ("GPIOA", 8), "sel": "MCO1SEL", "pre": "MCO1PRE",
        "fontes": {0: "HSI", 2: "HSE", 3: "PLL1Q", 4: "HSI48"}},
    2: {"pin": ("GPIOC", 9), "sel": "MCO2SEL", "pre": "MCO2PRE",
        "fontes": {0: "SYSCLK", 2: "HSE", 3: "PLL1P", 4: "CSI"}},
}


def mco_of(port: str, pin: int) -> int | None:
    return next((n for n, m in _MCO.items() if m["pin"] == (port, pin)), None)


class McoAggressor:
    """Saída de clock do RCC (MCO1 em PA8, MCO2 em PC9): fonte / prescaler."""

    def __init__(self, pal, which: int, sources_hz: dict[str, float]) -> None:
        self.pal, self.which, self.m = pal, which, _MCO[which]
        self.port, self.pin = self.m["pin"]
        self.sources = {code: (name, sources_hz.get(name, 0.0))
                        for code, name in self.m["fontes"].items()}
        self.saved = {f: pal.read_field("RCC", "CFGR", self.m[f]) for f in ("sel", "pre")}
        self.method = f"MCO{which}"

    def options(self) -> list[tuple[float, int, int, str]]:
        return [(hz / pre, code, pre, name) for code, (name, hz) in self.sources.items() if hz
                for pre in range(1, 16)]

    def prepare(self, freq: float, tol: float = 0.02) -> Plan:
        best = min(self.options(), key=lambda o: abs(o[0] - freq) / freq, default=None)
        if best is None or abs(best[0] - freq) / freq > tol:
            return Plan(freq, None, self.method, "sem fonte/prescaler do MCO nessa frequência")
        f, code, pre, name = best
        p = self.pal
        p.modify_field("RCC", "CFGR", self.m["sel"], code)
        p.modify_field("RCC", "CFGR", self.m["pre"], pre)
        self.stop()
        return Plan(freq, f, f"MCO{self.which} {name}/{pre}")

    def start(self) -> None:
        set_af(self.pal, self.port, self.pin, 0, speed=SPEED_VERY_HIGH)

    def stop(self) -> None:
        set_output(self.pal, self.port, self.pin, 0)

    def release(self) -> None:
        for f, v in self.saved.items():
            self.pal.modify_field("RCC", "CFGR", self.m[f], v)


# Laço Thumb na SRAM. r0 = &GPIOx_BSRR, r1 = set, r2 = reset, r3 = voltas, r4 = atraso
#   rápido:  str r1,[r0]; str r2,[r0]; adds r3,#1; b laço
#   atraso:  str r1,[r0]; mov r5,r4; 1: subs r5,#1; bne 1b; str r2,[r0]; (idem); adds r3,#1; b
_FAST = (0x6001, 0x6002, 0x3301, 0xE7FB)
_DELAY = (0x6001, 0x4625, 0x3D01, 0xD1FD, 0x6002, 0x4625, 0x3D01, 0xD1FD, 0x3301, 0xE7F5)
_DELAY_OFFSET = 0x20
DHCSR, DEMCR = 0xE000EDF0, 0xE000EDFC
DWT_CTRL, DWT_CYCCNT = 0xE0001000, 0xE0001004
_S_HALT = 1 << 17
_R0, _R1, _R2, _R3, _R4, _SP, _PC, _XPSR = 0, 1, 2, 3, 4, 13, 15, 16


def _words(halfwords: tuple[int, ...]) -> list[int]:
    hw = list(halfwords) + ([0xBF00] if len(halfwords) % 2 else [])     # nop de enchimento
    return [hw[i] | hw[i + 1] << 16 for i in range(0, len(hw), 2)]


class CpuCode:
    """Grava os laços na SRAM e salva/restaura memória, registradores e DWT."""

    def __init__(self, pal, sram_base: int) -> None:
        mem = pal.mem
        for need in ("halt", "resume", "read_core_register", "write_core_register"):
            if not hasattr(mem, need):
                raise RuntimeError("adaptador de debug sem controle do núcleo (halt/resume)")
        if not mem.read_mem32(DHCSR) & _S_HALT:
            raise RuntimeError("núcleo rodando (firmware?): o agressor por CPU exige o núcleo "
                               "parado — conecte em modo halt")
        self.mem, self.base = mem, sram_base
        n = (_DELAY_OFFSET + 4 * len(_words(_DELAY))) // 4
        self.saved_mem = [mem.read_mem32(sram_base + 4 * i) for i in range(n)]
        self.saved_regs = {r: mem.read_core_register(r)
                           for r in (_R0, _R1, _R2, _R3, _R4, 5, _SP, _PC, _XPSR)}
        self.saved_dwt = (mem.read_mem32(DEMCR), mem.read_mem32(DWT_CTRL))
        for i, w in enumerate(_words(_FAST)):
            mem.write_mem32(sram_base + 4 * i, w)
        for i, w in enumerate(_words(_DELAY)):
            mem.write_mem32(sram_base + _DELAY_OFFSET + 4 * i, w)
        mem.write_mem32(DEMCR, self.saved_dwt[0] | 1 << 24)               # TRCENA
        mem.write_mem32(DWT_CTRL, self.saved_dwt[1] | 1)                  # CYCCNTENA
        # (f do laço rápido, a, b): período ≈ a + b·atraso; igual para qualquer porta
        self.model: tuple[float, float, float] | None = None

    def restore(self) -> None:
        m = self.mem
        m.halt()
        for r, v in self.saved_regs.items():
            m.write_core_register(r, v)
        for i, w in enumerate(self.saved_mem):
            m.write_mem32(self.base + 4 * i, w)
        m.write_mem32(DWT_CTRL, self.saved_dwt[1])
        m.write_mem32(DEMCR, self.saved_dwt[0])


class CpuAggressor:
    """Qualquer pino: a CPU alterna o BSRR num laço na SRAM; frequência medida."""

    method = "CPU"

    def __init__(self, pal, port: str, pin: int, code: CpuCode, cpu_hz: float,
                 window_s: float = 0.01) -> None:
        self.pal, self.port, self.pin, self.code = pal, port, pin, code
        self.cpu_hz, self.window_s = cpu_hz, window_s
        bsrr = pal.device.peripheral(port).address_of("BSRR")
        self.regs = {_R0: bsrr, _R1: 1 << pin, _R2: 1 << (pin + 16)}
        self.delay: int | None = None             # None = laço rápido

    def _load(self, delay: int | None) -> None:
        m = self.code.mem
        for r, v in {**self.regs, _R3: 0, _R4: max(1, delay or 1)}.items():
            m.write_core_register(r, v)
        m.write_core_register(_SP, (self.code.base + 0x400) & ~7)
        m.write_core_register(_PC, self.code.base + (_DELAY_OFFSET if delay else 0))
        m.write_core_register(_XPSR, 1 << 24)

    def measure(self, delay: int | None) -> float:
        """Roda o laço por window_s e devolve a frequência no pino (voltas / s)."""
        m = self.code.mem
        set_output(self.pal, self.port, self.pin, 0)
        self.pal.modify_field(self.port, "OSPEEDR", f"OSPEEDR{self.pin}", SPEED_VERY_HIGH)
        self._load(delay)
        c0 = m.read_mem32(DWT_CYCCNT)
        m.resume()
        time.sleep(self.window_s)
        m.halt()
        cycles = (m.read_mem32(DWT_CYCCNT) - c0) & 0xFFFFFFFF
        turns = m.read_core_register(_R3)
        return turns * self.cpu_hz / cycles if cycles else 0.0

    def _calibrate(self) -> tuple[float, float, float]:
        """(f do laço rápido, a, b) com período ≈ a + b·atraso (atraso ≥ 1)."""
        if self.code.model is None:
            f_fast = self.measure(None)
            t1, t2 = 1 / self.measure(1), 1 / self.measure(64)
            b = (t2 - t1) / 63
            self.code.model = (f_fast, t1 - b, b)
            log.info("CPU: laço rápido %.4g Hz, período %.3g s + %.3g s por volta de atraso",
                     f_fast, t1 - b, b)
        return self.code.model

    def f_fast(self) -> float:
        return self._calibrate()[0]

    def prepare(self, freq: float) -> Plan:
        f_fast, a, b = self._calibrate()
        if freq > f_fast * 1.2:
            return Plan(freq, None, self.method,
                        f"acima do laço rápido da CPU ({f_fast / 1e6:.3g} MHz)")
        if freq >= f_fast * 0.8 or b <= 0:
            self.delay = None
        else:
            self.delay = max(1, round((1 / freq - a) / b))
        actual = self.measure(self.delay)
        self._load(self.delay)
        return Plan(freq, actual, self.method,
                    "laço rápido" if self.delay is None else f"atraso {self.delay}")

    def start(self) -> None:
        self.code.mem.resume()

    def stop(self) -> None:
        self.code.mem.halt()
        self._load(self.delay)                    # próxima rodada recomeça do início

    def release(self) -> None:
        self.code.mem.halt()
