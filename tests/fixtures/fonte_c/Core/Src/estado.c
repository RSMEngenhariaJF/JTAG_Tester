/* Máquina de estados, memória e pilha com defeitos plantados. */
#include <stdlib.h>
#include <string.h>
#include "app.h"

estado_t app_proximo(estado_t atual)
{
    switch (atual) {                       /* PLANTADO: falta ESTADO_FALHA e default */
    case ESTADO_PARADO:
        return ESTADO_ARMANDO;
    case ESTADO_ARMANDO:
        atual = ESTADO_RODANDO;            /* PLANTADO: cai no próximo case */
    case ESTADO_RODANDO:
        return atual;
    }
    return ESTADO_PARADO;
}

int app_soma_condicional(int liga)
{
    int valor;                             /* PLANTADO: pode ser usado sem valor */
    if (liga) {
        valor = 10;
    }
    return valor + 1;
}

int app_preenche(int n)
{
    int *buf = malloc(sizeof(int) * 8);    /* PLANTADO: sem conferir NULL */
    buf[0] = n;
    int r = buf[0];
    free(buf);
    return r;
}

uint32_t app_filtro(const uint8_t *amostras, int n)
{
    uint8_t janela[APP_BUFFER_LEN];        /* PLANTADO: vetor grande na pilha */
    uint32_t acc = 0;
    memcpy(janela, amostras, (size_t)n);
    for (int i = 0; i < n; i++) {
        acc += janela[i];
    }
    return acc;
}
