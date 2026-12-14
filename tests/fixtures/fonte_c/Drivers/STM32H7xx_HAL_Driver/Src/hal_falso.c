/* "Código do fabricante" sintético: deve ser ignorado por padrão. */
#include <stdint.h>

int hal_falso_compara(int a, unsigned b)
{
    return a < b;                          /* aviso de signed x unsigned */
}
