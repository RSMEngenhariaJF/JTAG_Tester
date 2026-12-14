/* Projeto sintético para os testes de core.firmware.source_check.
 * Cada função tem um defeito plantado de propósito (comentário "PLANTADO"). */
#ifndef APP_H
#define APP_H

#include <stdint.h>

#ifndef APP_BUFFER_LEN
#error "APP_BUFFER_LEN deve vir do -D do projeto (.cproject / compile_commands.json)"
#endif

typedef enum {
    ESTADO_PARADO = 0,
    ESTADO_ARMANDO,
    ESTADO_RODANDO,
    ESTADO_FALHA
} estado_t;

typedef struct {
    uint8_t  tipo;                         /* -Wpadded: 3 bytes de enchimento depois */
    uint32_t valor;
} registro_t;

int      app_conta_maiores(const int *v, unsigned n, unsigned limite);
int16_t  app_escala(int16_t bruto, int32_t ganho, int deslocamento);
float    app_media(const float *v, int n);
estado_t app_proximo(estado_t atual);
int      app_soma_condicional(int liga);
int      app_preenche(int n);
uint32_t app_filtro(const uint8_t *amostras, int n);

#endif
