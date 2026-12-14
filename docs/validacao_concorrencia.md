# Protocolo de validação em bancada — análise de concorrência e linha do tempo

> **RASCUNHO elaborado com apoio de IA.** Não é procedimento aprovado. Precisa de revisão
> técnica e de aprovação por pessoa diferente de quem redigiu antes de gerar evidência
> para o sistema de qualidade.

## 1. Objetivo

Confirmar em hardware que os blocos da categoria **Firmware** abaixo medem o que dizem medir:

| Bloco | O que validar |
|---|---|
| Concorrência: análise estática (sem placa) | Acha as suspeitas conhecidas do firmware demo |
| Concorrência: acessos à variável e race (SWO) | Detecta a race proposital no momento em que acontece |
| Linha do tempo (SWO) | Período e duração das interrupções batem com uma referência independente (osciloscópio) |
| Invariantes entre variáveis | Detecta o efeito acumulado da race |
| Histórico de execução (trace, J-Trace) | Ordem das funções e marcação de interrupções |

## 2. Equipamentos e software

- NUCLEO-F446RE (ST-Link V2-1 embarcado) — placa 1.
- NUCLEO-H753ZI (ST-Link V3 embarcado) — placa 2.
- J-Trace PRO com cabo de 20 pinos, para V6 e para repetir V2–V4 com J-Link.
- Osciloscópio Rigol MSO8000 (bloco *OscMedidas*), ponta no LED da Nucleo.
- JTAG_Tester na branch da Parte 3; firmware `firmware_demo/demo.elf` (anotar o SHA-256
  que o relatório registra no item "Firmware analisado").

## 3. Preparação

1. **Pino SWO (PB3):** conferir no manual da Nucleo se a ponte de solda do SWO está fechada
   (F446: UM1724; H753: UM2407). Nas placas próprias, conferir no esquemático se o PB3
   chega ao conector de debug.
2. Gravar `firmware_demo/demo.hex` na placa.
3. No projeto do JTAG_Tester: campo **Firmware (.elf)** = `firmware_demo/demo.elf`;
   **Sonda** sem isolador.
4. Clock: o demo roda no clock de reset (HSI). F446: **16 MHz** (SysTick = 1 ms).
   H753: **64 MHz** (SysTick = 0,25 ms). Informar no parâmetro *Clock da CPU* de cada bloco.
5. Para V3 e V4: escrever `g_pino_validacao = 1` (bloco *Variáveis* ou depurador) para ligar
   o pulso no LED (PA5 no F446, PB0 no H753). **Não fazer isso em placa própria.**

## 4. Procedimentos

### V1 — Análise estática (sem placa)
Rodar *Concorrência: análise estática* com o `.elf` do demo.
**Critério:** `g_corrida` = ALTA; `g_sem_volatile` e `g_tempo_us` = MÉDIA; `g_protegido` e
`g_ticks` = BAIXA; arquivo:linha aponta `incrementa_corrida` e `SysTick_Handler`.

### V2 — SWO chega (F446, depois H753)
Rodar *Console SWO* (porta 0), esperar `tick \d+`.
**Critério:** mensagens a cada 1000 ticks. No H753, se não chegar nada, variar o parâmetro
*Clock de referência do SWO* (registrar qual valor funcionou — ponto aberto do H7).

### V3 — Linha do tempo × osciloscópio
1. Osciloscópio no LED, medir período e largura do pulso (≥ 200 pulsos).
2. Rodar *Linha do tempo (SWO)*, 1 s, interrupções + amostras de PC.

**Critério:**

| Grandeza | Referência | Aceite (proposta, a definir pelo revisor) |
|---|---|---|
| Período do SysTick | 1,000 ms (F446) / 0,250 ms (H753) | ±1 % |
| Duração do SysTick | largura do pulso no osciloscópio | ±(2 µs + 5 %) — o pulso cobre quase todo o tratador |
| PendSV | 1 a cada 5 SysTicks | contagem ±1 |
| Overflows | — | 0 |

### V4 — Race no momento em que acontece
Rodar *Acessos à variável e race*, variáveis = `g_corrida`, 2 s.
**Critério:** ≥ 1 "atualização perdida" com *leu em* `incrementa_corrida`, *escrita intrusa*
`SysTick_Handler`; overflows = 0. Repetir com `g_protegido`: **0 race**.

### V5 — Invariante
Rodar *Invariantes*, regra `g_chamadas + 1000 * g_ticks - g_corrida < 1000`, 10 s,
leitura consistente.
**Critério:** a regra falha (a race do demo é frequente). Anotar o tempo até a 1ª violação.

### V6 — J-Trace (histórico de execução)
Placa com pinos de trace ligados ao conector de 20 pinos (Nucleo não tem: usar placa com
trace ou registrar como não executado). Rodar *Histórico de execução (trace)*.
**Critério:** sequência contém `SysTick_Handler` marcado "interrupção (vetor 15)" e
`incrementa_corrida` marcado "acessa g_corrida (alta)".

### V7 — Restauração
Depois de V3–V4, ler `DWT_CTRL` (0xE0001000) e `ITM_TCR` (0xE0000E80) com o bloco
*Variáveis* (`0xE0001000:u32`). **Critério:** iguais aos valores antes do teste.

## 5. Registros

Anexar ao registro de validação: os relatórios HTML/DOCX/PDF de cada bloco (com os
arquivos de evidência e SHA-256), as capturas do osciloscópio e a tabela do item V3
preenchida. Desvios e pontos abertos (clock do SWO no H7, V6) vão para a lista de pendências.

## 6. Limitações conhecidas

- Análise estática é heurística (ponteiros e chamadas indiretas não são seguidos).
- Banda do SWO: com overflow, a captura está incompleta e não serve como prova de ausência.
- O pylink não entrega carimbo de tempo do trace de instruções: a J-Trace dá a ordem exata,
  não o tempo.
- O caminho do SWO no STM32H7 (AP2) foi escrito pelo manual de referência e ainda não foi
  exercitado.
