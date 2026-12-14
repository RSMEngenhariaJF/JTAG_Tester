/*
 * hbr_trace.h — marcadores de entrada/saída de função para a linha do tempo do
 * JTAG_Tester (bloco "Firmware — Linha do tempo", fonte "marcadores").
 *
 * Uso:
 *     void controle(void)
 *     {
 *         HBR_TRACE_ENTRA();
 *         ...
 *         HBR_TRACE_SAI();
 *     }
 *
 * Cada marcador escreve no ITM (porta 30 = entra, 31 = sai) o endereço do nome
 * da função (__func__, que fica na flash); o software lê o nome no .elf.
 * Custo: uma escrita de 32 bits (alguns ciclos) quando o host ligou o ITM; sem
 * SWO ligado, só o teste de dois registradores. Altera de leve o tempo de
 * execução — use só nas funções que precisam de tempo exato.
 */
#ifndef HBR_TRACE_H
#define HBR_TRACE_H

#include <stdint.h>

#define HBR_ITM_PORT(n) (*(volatile uint32_t *)(0xE0000000u + 4u * (n)))
#define HBR_ITM_TER     (*(volatile uint32_t *)0xE0000E00u)
#define HBR_ITM_TCR     (*(volatile uint32_t *)0xE0000E80u)

static inline void hbr_itm32(uint32_t porta, uint32_t valor)
{
    if (!(HBR_ITM_TCR & 1u) || !(HBR_ITM_TER & (1u << porta))) {
        return;
    }
    for (uint32_t espera = 0; HBR_ITM_PORT(porta) == 0u; ++espera) {
        if (espera > 1000u) {
            return;                         /* SWO parado: não trava o firmware */
        }
    }
    HBR_ITM_PORT(porta) = valor;
}

#define HBR_TRACE_ENTRA() hbr_itm32(30u, (uint32_t)(uintptr_t)__func__)
#define HBR_TRACE_SAI()   hbr_itm32(31u, (uint32_t)(uintptr_t)__func__)

#endif
