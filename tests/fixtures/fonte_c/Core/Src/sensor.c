/* Conversões numéricas com defeitos plantados. */
#include "app.h"

int app_conta_maiores(const int *v, unsigned n, unsigned limite)
{
    int total = 0;
    for (int i = 0; i < n; i++) {          /* PLANTADO: signed x unsigned */
        if (v[i] > limite) {               /* PLANTADO: signed x unsigned */
            total++;
        }
    }
    return total;
}

int16_t app_escala(int16_t bruto, int32_t ganho, int deslocamento)
{
    int32_t produto = bruto * ganho;       /* pode passar de 16 bits */
    uint32_t shift = deslocamento;         /* PLANTADO: int -> unsigned (sinal) */
    return produto >> shift;               /* PLANTADO: 32 bits truncado para 16 */
}

float app_media(const float *v, int n)
{
    float soma = 0.0f;
    for (int i = 0; i < n; i++) {
        soma += v[i] * 0.5;                /* PLANTADO: promoção float -> double */
    }
    return soma / n;
}
