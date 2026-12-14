# Escopo ESP32 — ponto de extensão para alvos Espressif

> **RASCUNHO elaborado com apoio de IA.** Nada deste documento nem do código citado foi
> validado em hardware ESP32. Os comportamentos marcados como "esperado" vêm da
> documentação e do código-fonte do OpenOCD/ESP-IDF e precisam ser confirmados em bancada
> (seção 7). Revisão técnica por pessoa diferente de quem redigiu antes de usar como
> referência.

## 1. Situação

A plataforma suporta hoje STM32 (Cortex-M) pelo pyOCD (ST-Link/J-Link). Este trabalho abre o
caminho para ESP32 sem mudar nada do fluxo STM32:

| Peça | Arquivo | Estado |
|---|---|---|
| Perfis de alvo (família, arquitetura, núcleos, depuração, capacidades) | `src/core/target/profile.py` | pronto, testado em unidade |
| Cliente do servidor TCL do OpenOCD | `src/adapters/openocd/tcl.py` | pronto, testado contra servidor falso |
| Adaptador de memória/execução `OpenOcdMemory` | `src/adapters/openocd/memory.py` | pronto, testado contra servidor falso |
| Início opcional do OpenOCD (`launch_openocd`) | `src/adapters/openocd/launcher.py` | pronto (só procura o executável; não baixa nada) |
| Nome da sonda no relatório ("OpenOCD (JTAG)") | `src/core/firmware/context.py` | 1 linha |
| Testes | `tests/unit/test_openocd_adapter.py`, `tests/unit/test_target_profile.py` | sem hardware |

Ainda **não** feito: ligar o `OpenOcdMemory` à conexão da GUI (`app/services/device.py`), à
configuração de placa (`core/board/config.py`) e aos blocos (seção 5).

## 2. Perfis de alvo (`core.target.profile`)

`profile_for(nome)` reconhece nomes do pyOCD/CubeMX (`stm32f446retx`, `stm32h743xx`,
`STM32H753ZITx`, qualquer `stm32*`) e chips Espressif (`esp32`, `esp32-s3`/`esp32s3`,
`esp32s2`, `esp32c3`, `esp32c6`, `esp32h2`; módulos como `esp32-wroom-32` e `esp32-d0wd`
contam como ESP32). Nome desconhecido → perfil `generico`, conservador (só `mem-rw`).

| Família | Arquitetura | Núcleos | Depuração | Capacidades |
|---|---|---|---|---|
| stm32f4, stm32h7, stm32 (M3/M4/M7), stm32-m33 | armv7m / armv8m | 1 | swd-pyocd | mem-rw, mem-rw-running, dwt, itm-swo, pc-sampling, data-watch, cortexm-scb, etm, rtt, disasm |
| stm32-m0 (F0/L0/G0/C0) | armv6m | 1 | swd-pyocd | mem-rw, mem-rw-running, rtt, disasm |
| esp32 | xtensa-lx6 | 2 | jtag-openocd | mem-rw, apptrace |
| esp32s2 | xtensa-lx7 | 1 | jtag-openocd | mem-rw, apptrace |
| esp32s3 | xtensa-lx7 | 2 | jtag-openocd | mem-rw, apptrace |
| esp32c3, esp32c6, esp32h2 | riscv32 | 1 | jtag-openocd | mem-rw, apptrace, disasm |

- **Desmontagem:** o capstone instalado (5.0.7) tem RISC-V (`CS_ARCH_RISCV`) mas **não
  Xtensa**. Por isso só ARM e RISC-V têm `disasm`. Observação: a análise estática de
  concorrência (`static_races.py`) só entende Thumb; RISC-V teria de ser implementado.
- **Capacidades** descrevem o chip, não o que a plataforma já implementa. `apptrace` existe no
  ESP32, mas nenhum bloco usa app_trace ainda.
- `profile_from_elf(imagem, hint="")` usa o `e_machine` do .elf (ARM=40, Xtensa=94,
  RISC-V=243). O .elf não diz se é ESP32 ou ESP32-S3: com o nome do alvo do projeto em `hint`
  o perfil fica exato. Não foi preciso mexer em `elf.py` (os bytes já ficam em
  `FirmwareImage.data`).
- `elf_mismatch(perfil, imagem)` devolve um motivo quando o .elf é de outra arquitetura
  (ex.: .elf de STM32 num projeto ESP32).
- `profile_of(pal.mem)` devolve o perfil do adaptador em uso: `OpenOcdMemory.target_profile`;
  o alvo do pyOCD no `StLinkADIv5`; e **Cortex-M para qualquer outro adaptador** (simuladores,
  FT2232H), para não mudar o comportamento atual.
- `require(perfil, *capacidades)` devolve `None` ou o motivo em português para SKIP, ex.:
  `"ESP32: não tem DWT/ITM/SWO (são do Cortex-M); trace pelo app_trace do ESP-IDF (SystemView
  pelo JTAG) ainda não implementado na plataforma"`.

## 3. Adaptador OpenOCD (`adapters.openocd`)

O OpenOCD da Espressif (**openocd-esp32**) fala com o chip pelo ESP-PROG (FT2232H) ou pelo
USB-JTAG embutido (ESP32-S3/C3/C6/H2). A plataforma conversa com ele pelo servidor TCL
(porta 6666; comando e resposta terminados pelo byte 0x1A). Cada comando vai embrulhado em
`catch`, então erro do OpenOCD vira `OpenOcdError` com a mensagem dele.

`OpenOcdMemory` tem a interface que os blocos usam de `pal.mem`:

| Método | Comando OpenOCD |
|---|---|
| `read_mem32`, `read_block32` | `read_memory <addr> 32 <n>` (≥ 0.12); se não existir, `mdw` |
| `write_mem32`, `write_block32` | `write_memory <addr> 32 {…}`; se não existir, `mww` |
| `halt`, `resume`, `is_halted`/`state` | `halt`, `resume`, `[target current] curstate` (ou tabela de `targets`) |
| `reset_system`, `reset_and_halt` | `reset run`, `reset halt` |
| `cores`, `select_core` | `target names`, `targets <nome>` (ex.: `esp32.cpu1`) |
| `read_register("pc")` | `[target current] get_reg {pc}` (ou `reg pc`) |
| `paused()` | `halt` … `resume` em volta de várias leituras |
| `probe_description` | `version`, `adapter name` + perfil e núcleo |

Diferenças importantes em relação ao ST-Link (esperadas, a confirmar):

1. **Xtensa só acessa memória com o núcleo parado.** No modo automático
   (`halt_for_access=None`), na primeira recusa "target not halted" o adaptador passa a
   parar o núcleo em volta de cada acesso. A leitura deixa de ser "sem tocar no firmware":
   cada amostra para o(s) núcleo(s) por alguns milissegundos. O relatório deve dizer isso.
2. **Dois núcleos (ESP32, ESP32-S3):** o OpenOCD expõe `esp32.cpu0`/`esp32.cpu1` em grupo
   SMP; `halt` para os dois. `core=` escolhe o núcleo atual (registradores, estado); a
   memória é a mesma.
3. **Sem `read_core_register`** (índices do Cortex-M) — de propósito, para que blocos que
   leem registradores do Cortex-M não rodem num ESP32 por engano.
4. Endereços: RAM interna do ESP32 em `0x3FFAE000–0x3FFFFFFF` (DRAM) e
   `0x40070000–0x400BFFFF` (IRAM); flash mapeada por cache/MMU em `0x3F400000…` (DROM) e
   `0x400D0000…` (IROM). Outros chips têm mapas diferentes — conferir no TRM de cada um.

`launch_openocd(board_cfg, openocd_path=None)` procura o executável em `openocd_path`,
variável de ambiente `OPENOCD_ESP32` (arquivo ou pasta) e `openocd` no PATH; espera a porta TCL
abrir e devolve o processo (`stop()` ou `with`). A saída vai para um log na pasta temporária;
se o OpenOCD terminar antes, o erro traz as últimas linhas do log.

**Licença:** OpenOCD é GPL-2.0. Aqui ele é usado como programa externo (subprocesso + socket),
sem ser ligado ao código nem distribuído. **Não** incluir o OpenOCD nos instaladores
(`installers/`) nem no repositório.

## 4. Blocos de FIRMWARE sobre o OpenOCD

### 4.1 Devem funcionar como estão (só memória + ELF/DWARF) — a validar em bancada

| Bloco | Observação para ESP32 |
|---|---|
| Variáveis com limites (`variaveis.py`) | Leitura via `locate`/`read_scalar` testada contra o servidor falso com o `demo.elf`. No Xtensa cada amostra para o núcleo: o intervalo mínimo entre amostras sobe e a leitura é intrusiva. |
| Invariantes entre variáveis (`invariantes.py`) | Funciona, mas a opção "leitura consistente" fica desligada porque `context.can_halt()` exige `read_core_register`. No Xtensa a leitura já é feita com o núcleo parado (consistente por acesso, não entre variáveis). Ver 5.3. |
| Taxa de contadores (`taxa.py`) | Funciona; a incerteza de tempo cresce (cada leitura = halt + leitura + resume pelo TCP). |
| Identidade (`identidade.py`) | **Pendente.** A flash do ESP32 é SPI externa, vista por cache/MMU; a faixa padrão do bloco é de STM32 (`0x08000000…`). Os segmentos do .elf do ESP-IDF (IROM/DROM/IRAM/DRAM) podem ser comparados pela janela de cache se o OpenOCD ler essas faixas, mas isso não foi visto em bancada. Caminhos melhores: (a) ler `esp_app_desc.app_elf_sha256` do alvo (o ESP-IDF grava o SHA-256 do .elf na imagem) e comparar com o SHA-256 do .elf; (b) `flash read_bank` do OpenOCD; (c) `esptool read_flash` (outra ferramenta; GPL-2.0; usa a serial). A versão (`esp_app_desc.version`, `idf_ver`, `project_name`) já pode ser lida pelo bloco de variáveis. |
| Console RTT (`console_rtt.py`) | **Pendente.** O ESP-IDF não usa SEGGER RTT, e sim app_trace. RTT só funcionaria se o firmware incluísse a biblioteca RTT; mesmo assim, no Xtensa cada leitura do buffer para o núcleo. |

### 4.2 Não se aplicam ao ESP32 (dependem do Cortex-M ou do pyOCD/SEGGER)

| Bloco | Depende de | Capacidade para `require()` |
|---|---|---|
| Console SWO (ITM) | ITM/TPIU/SWO | `itm-swo` |
| Linha do tempo (SWO) | DWT + ITM/SWO | `dwt`, `itm-swo` |
| Concorrência: acessos à variável e race (SWO) | comparadores do DWT + SWO | `dwt`, `itm-swo`, `data-watch` |
| Perfil de execução (amostragem do PC) | DWT_PCSR | `pc-sampling` |
| Estado (execução, falhas, reset) | SCB/CFSR/HFSR, registradores Cortex-M | `cortexm-scb` (amostragem: `pc-sampling`) |
| Tempo de inicialização | AIRCR.SYSRESETREQ | `cortexm-scb` |
| Uso de pilha (marca d'água) | MSP + símbolos `_estack` do linker | `cortexm-scb` |
| Histórico de execução (J-Trace) | ETM + J-Trace | `etm` |
| Corrente × execução, Sonda SEGGER | J-Link/J-Trace | (já pulam se a sonda não for SEGGER) |
| Concorrência: análise estática | desmontagem Thumb | ver 5.2 (`is_arm` do perfil do .elf) |

As falhas no ESP32 ficam em EXCCAUSE/EPC1…/EXCVADDR (Xtensa) ou mcause/mepc/mtval (RISC-V),
não no SCB. Os endereços `0xE000xxxx` do Cortex-M não existem no ESP32: um bloco Cortex-M
rodando nele daria erro de acesso ou, pior, escreveria em outra coisa — por isso o `require()`
deve ser chamado **antes** de qualquer escrita.

## 5. Pontos de integração recomendados (não feitos aqui)

Os arquivos abaixo estavam sendo editados por outra sessão e não foram tocados.

### 5.1 Blocos com dependência de Cortex-M (`TESTES_PLATAFORMA/FIRMWARE/`)

Logo depois de `mem = pal.mem` em `_run`, antes de qualquer acesso:

```python
from core.target.profile import profile_of, require

motivo = require(profile_of(mem), "itm-swo")      # capacidades da tabela 4.2
if motivo:
    return self._skip(motivo)
```

| Arquivo | Capacidades |
|---|---|
| `console_swo.py` | `"itm-swo"` |
| `linha_do_tempo.py` | `"dwt", "itm-swo"` |
| `acessos_variavel.py` | `"dwt", "itm-swo", "data-watch"` |
| `perfil.py` | `"pc-sampling"` |
| `estado.py` | `"cortexm-scb"` (e `"pc-sampling"` só para a parte de amostragem) |
| `inicializacao.py` | `"cortexm-scb"` |
| `pilha.py` | `"cortexm-scb"` |
| `historico_trace.py` | `"etm"` |
| `identidade.py` | sem SKIP; em ESP, avisar que a faixa padrão é de STM32 e sugerir 4.1 |
| `console_rtt.py` | sem SKIP; em ESP, avisar (`require(..., "rtt")` como observação) |

Como `profile_of()` devolve Cortex-M para os adaptadores atuais e para os simuladores, os
testes existentes continuam iguais.

### 5.2 Análise estática (`concorrencia_estatica.py`)

Não depende da sonda, depende do .elf:

```python
from core.target.profile import profile_from_elf

if not profile_from_elf(image).is_arm:
    return self._skip("análise estática só desmonta ARM-Thumb hoje; " + (
        require(profile_from_elf(image), "disasm") or "RISC-V ainda não implementado"))
```

### 5.3 Outros

- `core/firmware/context.py::can_halt` exige `read_core_register`. Para o bloco de invariantes
  usar `paused()`/halt no ESP32, trocar por um teste de `halt`/`resume`/`is_halted` (e manter
  `read_core_register` só onde ele é de fato lido). Não alterado aqui para não mudar o bloco
  Estado.
- `app/services/device.py::connect`: se `profile_for(board.pyocd_target or board.target).debug
  == "jtag-openocd"`, criar `OpenOcdMemory(chip=board.target, core=…)` em vez de
  `StLinkADIv5`. O PAL exige SVD: a Espressif publica SVDs (repositório `esp-pacs`/`svd`,
  conferir licença) — ou permitir PAL sem SVD para blocos só de firmware.
- `core/board/config.py`: campos opcionais `openocd_cfg` (ex.: `board/esp32s3-builtin.cfg`) e
  `openocd_core`. Os perfis já trazem uma sugestão em `TargetProfile.openocd_args`.
- `firmware_audit` (`blockkit.py`): registrar `perfil.family` e o modo de acesso
  ("leitura com núcleo parado") para o relatório ser honesto sobre a intrusão.
- Dependências: nenhuma nova no `pyproject.toml` (só biblioteca padrão).

## 6. Pendências e como seriam feitas

| Tema | Caminho proposto |
|---|---|
| Linha do tempo / perfil no ESP32 | app_trace do ESP-IDF pelo JTAG: `esp sysview start file://cpu0.svdat file://cpu1.svdat` no openocd-esp32 e leitura do formato SystemView (descrito no manual SEGGER UM08027, já em `manuais/`). O firmware precisa de `CONFIG_APPTRACE_SV_ENABLE`. O visualizador SystemView da SEGGER tem licença própria — verificar antes de recomendar; o parser seria nosso. |
| Desmontagem Xtensa | capstone ≥ 6 tem Xtensa (não instalado; atualizar mexe no pyOCD, que depende do capstone) ou `xtensa-esp32-elf-objdump` do toolchain (GPL, como programa externo). Verificar licença e aprovação antes. |
| Falhas/estado do núcleo | `read_register("exccause")`, `epc1`, `excvaddr` (Xtensa) ou `mcause`, `mepc`, `mtval` (RISC-V); tabela de causas do TRM. Também o "panic" do ESP-IDF deixa o motivo na RAM (`esp_panic`/core dump). |
| Heap | `heap_caps` guarda as regiões em `registered_heaps` (lista de `heap_t`) com `multi_heap` por região; tamanhos livres/mínimos lidos pelo DWARF. Alternativa menos frágil: o firmware publicar `heap_caps_get_free_size`/`get_minimum_free_size` em variáveis e usar o bloco de variáveis. |
| Watchdogs (TWDT, RWDT/MWDT, IWDT) | Halt frequente (Xtensa) pode disparar watchdog. O openocd-esp32 trata os watchdogs de hardware durante o halt (esperado — confirmar); o TWDT do ESP-IDF mede tarefas e pode reclamar após pausas longas. Bloco futuro: ler os registros de configuração/contagem dos WDT pelo SVD. |
| Races em dois núcleos | Além de ISR × tarefa, há tarefa no núcleo 0 × tarefa no núcleo 1. A análise estática teria de considerar afinidade (`xTaskCreatePinnedToCore`) e spinlocks (`portMUX`/`portENTER_CRITICAL`); vigilância dinâmica por watchpoints (2 por núcleo) para o núcleo — intrusiva. |
| Identidade da flash | `esp_app_desc.app_elf_sha256` (preferido), `flash read_bank` do OpenOCD ou `esptool read_flash` + `esptool image_info`. |
| Console | app_trace (`esp apptrace start file://…`) ou a UART/USB-serial do ESP (`esp_log`). |

### 6.1 FreeRTOS do ESP-IDF (para a sessão que implementa `core/firmware/rtos.py`)

Este arquivo **não** foi criado nem editado aqui. Diferenças do FreeRTOS "vanilla" a tratar:

- **SMP com dois núcleos:** o TCB em execução é um vetor por núcleo. ESP-IDF v5.x:
  `pxCurrentTCBs[configNUMBER_OF_CORES]`; ESP-IDF v4.x: `pxCurrentTCB[portNUM_PROCESSORS]`
  (mesmo nome do vanilla, mas vetor). Detectar pelo tipo DWARF (vetor × ponteiro) em vez do
  nome.
- **TCB com `xCoreID`** (afinidade; `tskNO_AFFINITY` = `0x7FFFFFFF`). No kernel SMP da Amazon
  (opção do ESP-IDF 5.x) o campo é `uxCoreAffinityMask`. Ler os campos pelo DWARF, nunca por
  offset fixo.
- **Listas por núcleo:** `xPendingReadyList[portNUM_PROCESSORS]` (v4.x/IDF FreeRTOS);
  `uxSchedulerSuspended` e `xYieldPending` também podem ser vetores por núcleo.
- **Pilha:** `configRECORD_STACK_HIGH_ADDRESS=1` no ESP-IDF, então `pxEndOfStack` existe; o
  preenchimento é o mesmo `0xA5` (`tskSTACK_FILL_BYTE`) — marca d'água por tarefa funciona
  igual. Atenção: no ESP-IDF `usStackDepth`/`uxTaskGetStackHighWaterMark` contam **bytes**,
  não palavras.
- **Contexto salvo:** registradores de tarefa suspensa ficam em `XtExcFrame`/`XtSolFrame`
  (Xtensa, ABI com janelas de registradores) ou `RvExcFrame` (RISC-V) — diferente do frame de
  exceção do Cortex-M; reconstruir pilha de chamadas de tarefa parada é outro trabalho.
- **Seções críticas** com spinlock (`portMUX_TYPE`) em vez de só desabilitar interrupções.
- O próprio openocd-esp32 tem consciência de FreeRTOS para o GDB (`$_TARGETNAME configure
  -rtos FreeRTOS`), útil como referência cruzada na bancada.

## 7. Roteiro de bancada (primeiro ESP32)

Pré-requisitos (institucionais):

1. **Aprovação** da TI/Comitê de IA para instalar o OpenOCD da Espressif (ferramenta nova) e,
   se for usado, o ESP-IDF/esptool. Registrar a licença (OpenOCD GPL-2.0, uso como programa
   externo, não distribuído com a plataforma).
2. Instalação pela TI: openocd-esp32 (release oficial da Espressif ou `idf_tools.py install
   openocd-esp32`). Definir `OPENOCD_ESP32` com o caminho do `openocd.exe` (ou da pasta).
3. **Driver USB (Windows):** USB-JTAG embutido e ESP-PROG precisam de driver WinUSB/libusb
   (instalador de drivers do ESP-IDF ou Zadig, feito pela TI). Atenção: o ESP-PROG é um
   FT2232H com o mesmo VID/PID das placas FT2232H já usadas pela plataforma
   (`adapters/ft2232h`, pyftdi + libusb no canal A). Não ligar os dois ao mesmo tempo, ou
   selecionar pelo número de série (`adapter serial …`).

Conexão:

| Placa | Comando |
|---|---|
| ESP32-S3 / C3 / C6 / H2 pelo USB nativo (USB-JTAG embutido) | `openocd -f board/esp32s3-builtin.cfg` (trocar `s3` por `c3`, `c6`, `h2`) |
| ESP32 (clássico) ou ESP32-S2 com ESP-PROG | `openocd -f interface/ftdi/esp32_devkitj_v1.cfg -f target/esp32.cfg` (ou `target/esp32s2.cfg`) |
| ESP-WROVER-KIT | `openocd -f board/esp32-wrover-kit-3.3v.cfg` |

Conferir os nomes dos .cfg na pasta `share/openocd/scripts` da versão instalada. ESP-PROG:
ligar TMS/TCK/TDI/TDO/GND/3V3 nos GPIO 14/13/12/15 (ESP32 clássico) e não usar esses pinos no
firmware. No ESP32-S3 o USB-JTAG usa GPIO19/20 (o firmware não pode reconfigurar o USB).

Firmware de teste: compilar com informação de debug (`-Og`/`-O2 -g`, padrão do ESP-IDF),
guardar o `.elf` do `build/` e anotar o SHA-256.

Sequência (Python no ambiente da plataforma; ainda sem GUI):

```python
from pathlib import Path

from adapters.openocd import OpenOcdMemory, launch_openocd
from core.firmware.context import load_image
from core.firmware.expr import locate, read_scalar
from core.target.profile import elf_mismatch, profile_for

with launch_openocd("board/esp32s3-builtin.cfg") as ocd, \
        OpenOcdMemory(chip="esp32s3") as mem:
    print(mem.probe_description, mem.cores(), mem.state())
    img = load_image(Path("build/app.elf"))
    print(elf_mismatch(profile_for("esp32s3"), img))          # deve ser None
    print(read_scalar(mem, locate(img, "minha_variavel", mem)))
```

Verificações (anotar resultado e versão do OpenOCD):

| # | O que | Esperado |
|---|---|---|
| B1 | `mem.state()` com o firmware rodando; `halt`/`resume` | "running" → "halted" → "running"; firmware continua |
| B2 | `read_mem32` com o núcleo rodando, `halt_for_access=False` | Xtensa: erro "not halted" (confirma a hipótese 3.1); RISC-V: anotar o que acontece |
| B3 | Variável global conhecida (contador do `app_main`) lida no modo automático | valor coerente e crescente entre leituras |
| B4 | `write_mem32` numa variável de teste | firmware enxerga o novo valor |
| B5 | `cores()`, `select_core(1)`, `read_register("pc")` nos dois núcleos | PCs diferentes, dentro de funções do .elf |
| B6 | `reset_and_halt()` e `reset_system()` | núcleo parado no início / firmware reinicia (log da UART) |
| B7 | Leituras a 10 Hz por 10 min | sem reset por watchdog (TWDT/RWDT); anotar se houve |
| B8 | Leitura de `esp_app_desc` (struct) | versão e `app_elf_sha256` iguais aos do .elf (base para a identidade) |
| B9 | Leitura das faixas IROM/DROM mapeadas | anotar se o OpenOCD lê e se bate com o .elf |
| B10 | Mensagem de erro com o OpenOCD fechado | "OpenOCD não respondeu na porta 6666 — ele está rodando?" |

Só depois de B1–B6 aprovados vale ligar o adaptador à GUI (seção 5).
