# Análises de bugs de firmware — guia de uso e protocolo de validação

> **RASCUNHO elaborado com apoio de IA.** Não é procedimento aprovado. Precisa de revisão
> técnica e de aprovação por pessoa diferente de quem redigiu antes de gerar evidência
> para o sistema de qualidade. Os resultados abaixo foram obtidos **só em simulação**
> (`FirmwareTarget` + `.elf` de demonstração); a validação em bancada está na seção 5.

## 1. Mapa: bug → bloco

Todos ficam na categoria **Firmware** (ou **Robustez**) do JTAG_Tester. "Sem placa" =
roda só com o `.elf`; os demais leem o alvo pela sonda com o firmware rodando.

| Classe de bug | Bloco | Como detecta | Precisa de |
|---|---|---|---|
| Stack overflow (pior caso) | Auditoria estática do binário | quadro de cada função + grafo de chamadas + ISRs aninhadas | `.elf`; sem placa |
| Stack overflow (ocorrido) | Vigias de memória (pilha) / Uso de pilha | DWT vigia escrita no fundo da pilha / pintura na partida | SWO; reset |
| Buffer overflow | Vigias de memória (vetor) | DWT na palavra depois do vetor; aceita os donos do vizinho | SWO |
| Ponteiro nulo | Vigias de memória (nulo) + Estado | DWT em 0x00–0xFF; falha (CFSR/BFAR) com linha | SWO |
| Variável não inicializada | RAM suja | reset, pinta a RAM com 0x00/0xFF/0x5A, compara variáveis | reset+halt |
| Heap: vazamento/fragmentação | Monitor de heap | tendência do livre (FreeRTOS heap_4/5, newlib) | `.elf` com símbolos |
| Deadlock / inversão de prioridade | **RTOS (FreeRTOS)** | listas do kernel, dono do mutex, ciclo de espera; quem roda enquanto a tarefa alta espera | `.elf` com `-g` |
| Pilha por tarefa (RTOS) | RTOS (FreeRTOS) | marca d'água (0xA5) de cada TCB | `INCLUDE_uxTaskGetStackHighWaterMark` |
| ISR longa / tempestade / interrupção perdida | Linha do tempo (SWO) | duração, fome do `main`, período > 1,5× o esperado | SWO |
| Bloqueio em ISR (HAL_Delay, polling, malloc) | Auditoria estática | chamadas alcançáveis a partir dos vetores | sem placa |
| Reentrância / race | Auditoria + Concorrência estática; Acessos à variável | funções/variáveis usadas em mais de um contexto; DWT ao vivo | sem placa / SWO |
| Flag não limpa | Linha do tempo | ISR re-disparando sem parar (tempestade) | SWO |
| Contador que vira (49 dias) | Virada de contador | escreve o contador perto de 2³² e observa | escrita em RAM |
| PLL / wait states / BOR / watchdog | Configuração do chip | registradores lidos × SVD × tabela do RM | SVD do chip |
| Periférico ligado sem uso / usado sem clock | Configuração do chip | bits `*EN` do RCC × acessos no binário | SVD |
| Retorno HAL ignorado | Auditoria estática | r0 não usado depois de `HAL_*` que retorna `HAL_StatusTypeDef` | sem placa |
| Float sem FPU | Auditoria estática | chamadas a `__aeabi_f*` / `__*sf3` | sem placa |
| Overflow inteiro, signed/unsigned, UB, máquina de estados | Análise do código-fonte C; build UBSan; Vigias (estado) | `-Wall -Wextra -fanalyzer`; trap `udf #255` reconhecido no bloco Estado | código-fonte / GCC |
| Watchdog mal alimentado | Auditoria estática + Configuração | refresh dentro de ISR; IWDG por hardware | sem placa / SVD |
| Brown-out, queda na gravação, bounce | Robustez (brown-out, queda de energia, glitch) | fonte/gerador SCPI | instrumentos |

## 2. Bare-metal com HAL

1. Compile com `-g` (Debug); o bloco usa o `.elf` do projeto ou o indicado no campo `.elf`.
2. Rode primeiro a **Auditoria estática** (sem placa). Informe o tamanho da pilha
   (`_Min_Stack_Size` do linker é lido automaticamente quando existe). Use
   `profundidade` para recursões cujo limite você conhece.
3. Com a placa: **Vigias de memória** (pilha + vetores críticos + nulo + estados),
   **Linha do tempo** (com `periodos`: `SysTick = 1 ms; TIM6 = 10 ms`), **Monitor de heap**.
4. **Configuração do chip** com o clock esperado (HCLK).
5. Os blocos aceitam *Ações durante o teste* (`g_modo = 1 @ 0.5 s`) para ligar modos
   de teste do firmware no meio da captura.

## 3. FreeRTOS

1. `FreeRTOSConfig.h` recomendado para diagnóstico:
   `configUSE_TRACE_FACILITY 1`, `configQUEUE_REGISTRY_SIZE ≥ nº de mutexes/filas`,
   `INCLUDE_uxTaskGetStackHighWaterMark 1`, `configRECORD_STACK_HIGH_ADDRESS 1`.
2. Registre os objetos: `vQueueAddToRegistry(mutex, "nome")` (ou guarde o handle numa
   variável global; o nome da variável vira o nome do objeto).
3. Bloco **RTOS (FreeRTOS)**: tabela de tarefas (prioridade atual/base — base diferente
   = herança de prioridade ativa), estado, objeto esperado, pilha usada;
   deadlock confirmado em duas leituras; "espera máxima com prioridade menor rodando"
   reprova inversão.
4. A auditoria estática e a concorrência estática reconhecem as tarefas
   (`xTaskCreate`, `osThreadNew`, `osThreadCreate`) como contextos e calculam a pilha de
   cada uma; variáveis internas do kernel e da HAL são ignoradas.
5. ESP-IDF (FreeRTOS SMP, `pxCurrentTCBs[]`): o leitor suporta a forma, **não validado**.

## 4. ESP32 (escopo aberto)

Ver `docs/esp32_escopo.md`. Blocos que dependem de DWT/ITM/SWO/ETM/SCB pulam (SKIP) com
o motivo quando o alvo é ESP32; auditoria e concorrência estáticas pulam para `.elf`
que não é ARM. Acesso pelo OpenOCD (licença GPL; instalar o `openocd-esp32` depende de
aprovação da TI / Comitê de IA).

## 5. Validação em bancada (pendente)

Firmwares: `firmware_demo/demo.hex` (variável `g_bug`) e `firmware_demo/rtos/rtos_demo.hex`
(variável `g_bug_rtos`). Cada defeito liga com um bit; anote o SHA-256 do `.elf` que o
relatório registra.

| # | Firmware / bit | Bloco | Esperado | Resultado |
|---|---|---|---|---|
| V1 | demo, nenhum | Auditoria estática | alta: watchdog em ISR, HAL_Delay em ISR, pilha > 100 %; média: recursão, `formata_valor` não reentrante, retorno HAL ignorado | |
| V2 | demo, `g_bug = 1` (vetor) | Vigias (vetor `g_rx_buf`) | 1 violação, PC em `copia_comando` | |
| V3 | demo, `g_bug = 2` (nulo) | Vigias (nulo) | leitura em 0x00–0xFF em `le_milivolts` | |
| V4 | demo, `g_bug = 4` (estado) | Vigias (`g_estado`) | valor 7 fora do enum + transição proibida | |
| V5 | demo, `g_bug = 8` (pilha) | Vigias (pilha) | escrita no fundo da pilha | |
| V6 | demo, `g_bug = 16` | Monitor de heap, 60 s | VAZAMENTO, inclinação negativa | |
| V7 | demo, `g_bug = 32` | Linha do tempo com `periodos` | tempestade de PendSV; `main` sem rodar | |
| V8 | demo, `g_bug = 64` | Linha do tempo | SysTick atrasado/perdido | |
| V9 | demo | Virada de contador (`uwTick`) | comportamento na virada registrado | |
| V10 | demo | RAM suja (`media_bug`) | valor muda com o padrão; `media_ok` não | |
| V11 | demo | Configuração do chip | clock e wait states coerentes com o RM | |
| R1 | rtos, nenhum | RTOS (FreeRTOS) | 8 tarefas, sem deadlock, pilhas < 90 % | |
| R2 | rtos, `g_bug_rtos = 1` | RTOS | DEADLOCK sensor ↔ comms (mutex_a / mutex_b) | |
| R3 | rtos, `g_bug_rtos = 2` | RTOS, `espera_max_ms = 20` | alta espera `trava` ~60 ms com `media` rodando | |
| R4 | rtos, `g_bug_rtos = 4` | RTOS | pilha de `estouro` > 90 % | |
| R5 | rtos, `g_bug_rtos = 8` | Monitor de heap | VAZAMENTO ~29 kB/min (48 B / 100 ms) | |

Critério: cada linha com o resultado esperado e o controle (bit desligado) sem
apontamento. Divergências viram registro de não conformidade da ferramenta.
