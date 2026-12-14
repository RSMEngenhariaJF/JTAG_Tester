/*
 * Firmware de demonstração da análise de firmware (TESTES_PLATAFORMA/FIRMWARE).
 *
 * Roda em qualquer Cortex-M3/M4/M7 com flash em 0x08000000 e RAM em
 * 0x20000000 (NUCLEO-F446RE e NUCLEO-H753ZI): só usa o núcleo (SysTick, SCB);
 * periférico só o pino de validação, sob pedido. Clock = o de reset (HSI).
 *
 * Serve para validar os blocos em bancada e como .elf de referência dos
 * testes automáticos. O que ele oferece:
 *   - variáveis de todos os tipos que o leitor de ELF precisa tratar
 *     (struct aninhada, ponteiro, vetor, enum, campos de bits, float, união);
 *   - contadores (g_loops, g_ticks) para o bloco de taxa;
 *   - g_ready = 1 depois de ~200 ticks do SysTick (tempo de inicialização);
 *   - funções com carga diferente para o perfil por amostragem do PC;
 *   - uso de pilha conhecido (recursão no boot);
 *   - console RTT próprio (mesmo layout público do SEGGER RTT, símbolo
 *     _SEGGER_RTT): "boot ok", "tick N" a cada 1000 ticks e resposta a
 *     comandos ("ping" -> "pong", "falha" -> provoca HardFault);
 *   - "tick N" também sai pelo ITM porta 0 (SWO) quando o host liga o ITM;
 *   - g_cmd = 1 (escrito pelo depurador) também provoca a falha: divisão por
 *     zero com DIV_0_TRP ligado -> UsageFault escalada para HardFault;
 *   - concorrência (Parte 3): race proposital em g_corrida (RMW no principal
 *     sem proteção + escrita no SysTick), a mesma operação protegida
 *     (g_protegido), variável sem volatile (g_sem_volatile), variável de 64 bits
 *     (g_tempo_us), 2ª interrupção (PendSV a cada 5 ticks) e marcadores
 *     hbr_trace.h em trabalho_pesado. Invariante: sem race,
 *     g_chamadas + 1000 * g_ticks - g_corrida < 1000;
 *   - g_pino_validacao = 1 (escrito pelo depurador) liga um pulso no LED da
 *     Nucleo (PA5 no F446, PB0 no H753) durante cada SysTick, para conferir a
 *     linha do tempo com o osciloscópio. Único acesso a periférico, só sob pedido;
 *   - defeitos plantados (auditoria estática e vigias em execução), cada um com
 *     um controle correto ao lado. Os estáticos estão sempre no binário; os de
 *     execução só acontecem quando o host liga o bit em g_bug (BUG_*):
 *       estático: watchdog alimentado no SysTick, HAL_Delay dentro do PendSV,
 *       retorno HAL_StatusTypeDef ignorado, função não reentrante (formata_valor,
 *       principal + PendSV), heap (pvPortMalloc/vPortFree no layout do heap_4
 *       do FreeRTOS), variável local sem inicialização (media_bug);
 *       execução: estouro de vetor para o vizinho, leitura por ponteiro nulo,
 *       estado inválido na máquina de estados, estouro da pilha, vazamento de
 *       heap, interrupção que se re-dispara (flag não limpa), HAL_Delay em
 *       interrupção (trava o SysTick);
 *       contador que vira (49 dias): agenda_bug compara uwTick com ">" e
 *       agenda_ok com subtração; o host escreve uwTick perto de 2^32.
 */

#include <stdint.h>

#include "hbr_trace.h"

/* ── Registradores do núcleo (ARMv7-M) ─────────────────────────────────── */
#define SYST_CSR   (*(volatile uint32_t *)0xE000E010u)
#define SYST_RVR   (*(volatile uint32_t *)0xE000E014u)
#define SYST_CVR   (*(volatile uint32_t *)0xE000E018u)
#define SCB_CCR    (*(volatile uint32_t *)0xE000ED14u)
#define CCR_DIV_0_TRP (1u << 4)
#define ITM_PORT0  (*(volatile uint32_t *)0xE0000000u)
#define ITM_TER    (*(volatile uint32_t *)0xE0000E00u)
#define ITM_TCR    (*(volatile uint32_t *)0xE0000E80u)
#define SCB_ICSR   (*(volatile uint32_t *)0xE000ED04u)
#define ICSR_PENDSVSET (1u << 28)
#define SCB_CPUID  (*(volatile uint32_t *)0xE000ED00u)
#define REG(a)     (*(volatile uint32_t *)(a))

/* ── Tipos usados pelos testes do leitor de ELF ────────────────────────── */
typedef enum { MODO_PARADO = 0, MODO_INICIANDO = 1, MODO_RODANDO = 2, MODO_FALHA = 3 } modo_t;

struct calibracao {
    float    ganho;
    int16_t  offset;
};

struct sensor {
    uint16_t          raw[4];
    int32_t           milivolts;
    struct calibracao cal;
    modo_t            modo;
};

struct flags {
    unsigned ligado   : 1;
    unsigned nivel    : 3;
    unsigned contagem : 4;
    unsigned reservado: 24;
};

union palavra {
    uint32_t u32;
    uint8_t  bytes[4];
};

/* ── Variáveis observadas pelos blocos ─────────────────────────────────── */
const char        g_fw_version[] = "demo-1.0.0";
volatile uint32_t g_loops;
volatile uint32_t g_ticks;
volatile uint8_t  g_ready;
volatile uint32_t g_cmd;
volatile modo_t   g_modo = MODO_INICIANDO;
struct sensor     g_sensor = { {100, 200, 300, 400}, 3300, {1.5f, -12}, MODO_PARADO };
struct sensor    *g_sensor_ptr = &g_sensor;
volatile float    g_temp_c = 25.5f;
volatile int16_t  g_hist[8] = { -4, -3, -2, -1, 0, 1, 2, 3 };
volatile struct flags g_flags = { 1, 5, 9, 0 };
volatile union palavra g_palavra = { 0x11223344u };
static volatile uint32_t s_privado = 0xCAFEF00Du;
volatile uint32_t g_profundidade;

/* ── Concorrência (Parte 3): padrões conhecidos para validar a análise ──── */
volatile uint32_t g_corrida;        /* RMW no principal sem proteção + escrita no SysTick */
volatile uint32_t g_chamadas;       /* quantas vezes o principal incrementou g_corrida */
volatile uint32_t g_protegido;      /* mesmo padrão, com interrupções desligadas */
uint32_t          g_sem_volatile;   /* escrito no SysTick, lido no principal, sem volatile */
volatile uint64_t g_tempo_us;       /* 64 bits escrito no SysTick e lido no principal */
volatile uint32_t g_pendsv;         /* contador do PendSV (2ª interrupção) */
volatile uint32_t g_pino_validacao; /* host escreve 1: pulso no LED a cada SysTick */

/* ── RTT mínimo (layout público do SEGGER RTT; implementação própria) ─── */
typedef struct {
    const char       *name;
    char             *buffer;
    uint32_t          size;
    volatile uint32_t wr_off;
    volatile uint32_t rd_off;
    uint32_t          flags;
} rtt_buf_t;

typedef struct {
    char      id[16];
    int32_t   max_up;
    int32_t   max_down;
    rtt_buf_t up[1];
    rtt_buf_t down[1];
} rtt_cb_t;

static char rtt_up_mem[1024];
static char rtt_down_mem[64];
rtt_cb_t _SEGGER_RTT;

static void rtt_init(void)
{
    static const char nome[] = "Terminal";
    _SEGGER_RTT.max_up = 1;
    _SEGGER_RTT.max_down = 1;
    _SEGGER_RTT.up[0] = (rtt_buf_t){ nome, rtt_up_mem, sizeof rtt_up_mem, 0, 0, 0 };
    _SEGGER_RTT.down[0] = (rtt_buf_t){ nome, rtt_down_mem, sizeof rtt_down_mem, 0, 0, 0 };
    /* O identificador vai por último e de trás para frente, para o host não
     * achar um bloco pela metade (mesma ideia do SEGGER RTT). */
    static const char id[] = "SEGGER RTT";
    for (int i = (int)sizeof id - 1; i >= 0; --i) {
        _SEGGER_RTT.id[i] = id[i];
    }
}

static void rtt_write(const char *s)
{
    rtt_buf_t *b = &_SEGGER_RTT.up[0];
    while (*s) {
        uint32_t next = (b->wr_off + 1u) % b->size;
        if (next == b->rd_off) {
            return;                         /* cheio: descarta (modo não bloqueante) */
        }
        b->buffer[b->wr_off] = *s++;
        b->wr_off = next;
    }
}

static int rtt_read_line(char *dst, int max)
{
    rtt_buf_t *b = &_SEGGER_RTT.down[0];
    static char linha[32];
    static int n;
    while (b->rd_off != b->wr_off) {
        char c = b->buffer[b->rd_off];
        b->rd_off = (b->rd_off + 1u) % b->size;
        if (c == '\n' || c == '\r') {
            if (n == 0) {
                continue;
            }
            int len = n < max - 1 ? n : max - 1;
            for (int i = 0; i < len; ++i) {
                dst[i] = linha[i];
            }
            dst[len] = '\0';
            n = 0;
            return len;
        }
        if (n < (int)sizeof linha) {
            linha[n++] = c;
        }
    }
    return 0;
}

static void u32_texto(uint32_t v, char *dst)
{
    char tmp[11];
    int n = 0;
    do {
        tmp[n++] = (char)('0' + v % 10u);
        v /= 10u;
    } while (v);
    while (n) {
        *dst++ = tmp[--n];
    }
    *dst = '\0';
}

static int igual(const char *a, const char *b)
{
    while (*a && *a == *b) {
        ++a;
        ++b;
    }
    return *a == *b;
}

/* printf por SWO: só escreve se o host ligou o ITM e a porta 0. */
static void itm_write(const char *s)
{
    if (!(ITM_TCR & 1u) || !(ITM_TER & 1u)) {
        return;
    }
    while (*s) {
        for (uint32_t espera = 0; ITM_PORT0 == 0u; ++espera) {
            if (espera > 10000u) {
                return;                     /* SWO parado: não trava o firmware */
            }
        }
        *(volatile uint8_t *)&ITM_PORT0 = (uint8_t)*s++;
    }
}

/* ── Falha provocada ───────────────────────────────────────────────────── */
volatile uint32_t g_divisor;

__attribute__((noinline)) void provoca_falha(void)
{
    SCB_CCR |= CCR_DIV_0_TRP;
    g_loops = g_loops / g_divisor;          /* g_divisor = 0 -> UsageFault -> HardFault */
}

/* ── Carga para o perfil ───────────────────────────────────────────────── */
__attribute__((noinline)) void trabalho_pesado(void)
{
    HBR_TRACE_ENTRA();
    volatile uint32_t acc = 0;
    for (uint32_t i = 0; i < 3000u; ++i) {
        acc += i * 7u;
    }
    HBR_TRACE_SAI();
}

__attribute__((noinline)) void trabalho_leve(void)
{
    volatile uint32_t acc = 0;
    for (uint32_t i = 0; i < 1000u; ++i) {
        acc += i;
    }
}

__attribute__((noinline)) void ocioso(void)
{
    for (volatile uint32_t i = 0; i < 6000u; ++i) {
    }
}

/* Uso de pilha conhecido: ~64 bytes de quadro por nível. */
__attribute__((noinline)) uint32_t recursao(uint32_t n)
{
    volatile uint32_t local[12];
    local[0] = n;
    g_profundidade = n;
    return n ? recursao(n - 1u) + local[0] : 0u;
}

/* ── Concorrência ──────────────────────────────────────────────────────── */
__attribute__((noinline)) void atraso_curto(void)
{
    for (volatile uint32_t i = 0; i < 20u; ++i) {
    }
}

/* Race proposital: a escrita do SysTick entre a leitura e a escrita se perde. */
__attribute__((noinline)) void incrementa_corrida(void)
{
    uint32_t v = g_corrida;
    atraso_curto();                         /* janela larga: o SysTick cai aqui com frequência */
    g_corrida = v + 1u;
    ++g_chamadas;
}

/* Mesmo padrão, protegido: interrupções desligadas durante a leitura-escrita. */
__attribute__((noinline)) void incrementa_protegido(void)
{
    __asm volatile ("cpsid i" ::: "memory");
    g_protegido = g_protegido + 1u;
    __asm volatile ("cpsie i" ::: "memory");
}

__attribute__((noinline)) uint32_t le_compartilhados(void)
{
    uint64_t t = g_tempo_us;                /* 64 bits: duas leituras de 32 */
    return g_sem_volatile + (uint32_t)t;
}

/* Pulso para comparar com o osciloscópio: LD2 (PA5) na NUCLEO-F446RE ou LD1 (PB0)
 * na NUCLEO-H753ZI. Só liga quando o host escreve g_pino_validacao = 1: em placa
 * própria esses pinos podem ter outra função. */
static volatile uint32_t *volatile s_bsrr;
static volatile uint32_t s_bit;

static void pino_init(void)
{
    uint32_t parte = (SCB_CPUID >> 4) & 0xFFFu;
    if (parte == 0xC24u) {                  /* Cortex-M4 */
        REG(0x40023830u) |= 1u;             /* RCC_AHB1ENR.GPIOAEN */
        (void)REG(0x40023830u);
        REG(0x40020000u) = (REG(0x40020000u) & ~(3u << 10)) | (1u << 10);
        s_bit = 1u << 5;
        s_bsrr = &REG(0x40020018u);
    } else if (parte == 0xC27u) {           /* Cortex-M7 */
        REG(0x580244E0u) |= 1u << 1;        /* RCC_AHB4ENR.GPIOBEN */
        (void)REG(0x580244E0u);
        REG(0x58020400u) = (REG(0x58020400u) & ~3u) | 1u;
        s_bit = 1u;
        s_bsrr = &REG(0x58020418u);
    }
}

static inline void pino(int ligado)
{
    if (s_bsrr) {
        *s_bsrr = ligado ? s_bit : s_bit << 16;
    }
}

/* ── Defeitos plantados (com controle correto ao lado) ─────────────────── */
#define BUG_ESTOURO_VETOR   (1u << 0)   /* copia 12 bytes em g_rx_buf[8] (uma vez)          */
#define BUG_PONTEIRO_NULO   (1u << 1)   /* lê o sensor por ponteiro nulo (uma vez)          */
#define BUG_ESTADO_INVALIDO (1u << 2)   /* g_estado = 7, fora do enum (uma vez)             */
#define BUG_PILHA           (1u << 3)   /* recursão de 90 níveis: estoura os 4 KB (uma vez) */
#define BUG_VAZAMENTO       (1u << 4)   /* aloca 32 B a cada 500 voltas sem liberar         */
#define BUG_TEMPESTADE_ISR  (1u << 5)   /* PendSV se re-dispara (flag não limpa)            */
#define BUG_DELAY_EM_ISR    (1u << 6)   /* HAL_Delay(2) no PendSV: SysTick não entra        */
#define BUGS_UMA_VEZ (BUG_ESTOURO_VETOR | BUG_PONTEIRO_NULO | BUG_ESTADO_INVALIDO | BUG_PILHA)

volatile uint32_t g_bug;            /* host liga os BUG_* acima */
volatile uint32_t uwTick;           /* como o da HAL: +1 a cada SysTick */

/* HAL mínima (só o necessário para os padrões; não é a HAL da ST) */
typedef enum { HAL_OK = 0, HAL_ERROR = 1, HAL_BUSY = 2, HAL_TIMEOUT = 3 } HAL_StatusTypeDef;
volatile uint32_t g_i2c_ultimo;
volatile uint32_t g_erros_i2c;

__attribute__((noinline)) HAL_StatusTypeDef demo_i2c_envia(uint8_t endereco, uint32_t valor)
{
    g_i2c_ultimo = valor;
    return (endereco & 1u) ? HAL_ERROR : HAL_OK;   /* endereço ímpar: sem resposta */
}

/* Espera ocupada pelo uwTick, como HAL_Delay. Dentro de uma interrupção de mesma
 * prioridade do SysTick, uwTick não anda: trava. A saída pelo bit só existe para
 * o host poder destravar a placa de demonstração. */
__attribute__((noinline)) void HAL_Delay(uint32_t ms)
{
    uint32_t t0 = uwTick;
    while ((uwTick - t0) < ms) {
        if (!(g_bug & BUG_DELAY_EM_ISR)) {
            break;
        }
    }
}

/* Watchdog: escreve a chave de recarga (0xAAAA) num registrador simulado em RAM
 * (o IWDG real fica em endereços diferentes no F4 e no H7). */
volatile uint32_t g_wdt_kr;

__attribute__((noinline)) void demo_watchdog_refresh(void)
{
    g_wdt_kr = 0xAAAAu;
}

/* Não reentrante: buffer estático e global sem proteção; chamada pelo principal
 * e pelo PendSV. */
volatile uint32_t g_fmt_ultimo;
static char s_fmt[12];

__attribute__((noinline)) const char *formata_valor(uint32_t v)
{
    g_fmt_ultimo = v;
    u32_texto(v, s_fmt);
    return s_fmt;
}

/* Contador que vira (2^32): o ">" falha na virada; a subtração não. */
volatile uint32_t g_eventos_bug;
volatile uint32_t g_eventos_ok;
static uint32_t s_prazo_bug = 100u;
static uint32_t s_prazo_ok = 100u;

__attribute__((noinline)) void agenda_bug(void)
{
    if (uwTick > s_prazo_bug) {
        s_prazo_bug = uwTick + 100u;
        ++g_eventos_bug;
    }
}

__attribute__((noinline)) void agenda_ok(void)
{
    if ((int32_t)(uwTick - s_prazo_ok) >= 0) {
        s_prazo_ok = uwTick + 100u;
        ++g_eventos_ok;
    }
}

/* Variável local sem inicialização: o resultado depende do lixo da pilha. */
volatile uint32_t g_media_bug;
volatile uint32_t g_media_ok;

#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wuninitialized"
#pragma GCC diagnostic ignored "-Wmaybe-uninitialized"
__attribute__((noinline)) uint32_t media_bug(void)
{
    volatile uint32_t acc;
    for (uint32_t i = 4u; i < 8u; ++i) {
        acc += (uint32_t)g_hist[i];
    }
    return acc / 4u;
}
#pragma GCC diagnostic pop

__attribute__((noinline)) uint32_t media_ok(void)
{
    volatile uint32_t acc = 0u;
    for (uint32_t i = 4u; i < 8u; ++i) {
        acc += (uint32_t)g_hist[i];
    }
    return acc / 4u;
}

/* Estouro de vetor: g_rx_buf[8] seguido de g_rx_vizinho (seção própria, nessa ordem). */
__attribute__((section(".bss.rx"))) char g_rx_buf[8];
__attribute__((section(".bss.rx"))) volatile uint32_t g_rx_vizinho;
volatile uint32_t g_rx_copias;

__attribute__((noinline)) void copia_comando(const char *src, uint32_t n)
{
    for (uint32_t i = 0; i < n; ++i) {    /* DEFEITO: não confere o tamanho de g_rx_buf */
        g_rx_buf[i] = src[i];
    }
    ++g_rx_copias;
}

__attribute__((noinline)) void copia_comando_ok(const char *src, uint32_t n)
{
    if (n > sizeof g_rx_buf) {
        n = sizeof g_rx_buf;
    }
    for (uint32_t i = 0; i < n; ++i) {
        g_rx_buf[i] = src[i];
    }
    ++g_rx_copias;
}

__attribute__((noinline)) void zera_vizinho(void)
{
    g_rx_vizinho = 0x600DF00Du;           /* único escritor legítimo do vizinho */
}

/* Ponteiro nulo: lê p->milivolts (deslocamento 8) com p = 0. No H7 o endereço 8
 * é a ITCM e no F4 é o alias da flash: não falha, lê lixo em silêncio. */
struct sensor *volatile g_sensor_nulo;
volatile int32_t g_lido;

__attribute__((noinline)) int32_t le_milivolts(const struct sensor *p)
{
    return p->milivolts;
}

/* Máquina de estados sem "default": um estado inválido fica preso. */
typedef enum { EST_OCIOSO = 0, EST_MEDINDO = 1, EST_ENVIANDO = 2 } estado_t;
volatile estado_t g_estado;
volatile uint32_t g_ciclos_maquina;

__attribute__((noinline)) void maquina(void)
{
    switch (g_estado) {
    case EST_OCIOSO:
        if ((g_loops & 0x3Fu) == 0u) {
            g_estado = EST_MEDINDO;
        }
        break;
    case EST_MEDINDO:
        g_estado = EST_ENVIANDO;
        break;
    case EST_ENVIANDO:
        g_estado = EST_OCIOSO;
        ++g_ciclos_maquina;
        break;
    }
}

/* Heap no layout do heap_4 do FreeRTOS (implementação própria, primeiro encaixe
 * com fusão de vizinhos), para o monitor de heap ler xFreeBytesRemaining,
 * xMinimumEverFreeBytesRemaining e a lista livre (xStart / pxEnd). */
typedef struct bloco {
    struct bloco *pxNextFreeBlock;
    uint32_t      xBlockSize;            /* bit 31 = em uso */
} BlockLink_t;

#define HEAP_TAM       3072u
#define HEAP_CAB       ((uint32_t)sizeof(BlockLink_t))
#define HEAP_EM_USO    0x80000000u
static uint8_t ucHeap[HEAP_TAM] __attribute__((aligned(8)));
static BlockLink_t xStart;
static BlockLink_t *pxEnd;
static uint32_t xFreeBytesRemaining;
static uint32_t xMinimumEverFreeBytesRemaining;
static uint32_t xNumberOfSuccessfulAllocations;
static uint32_t xNumberOfSuccessfulFrees;

static void heap_init(void)
{
    BlockLink_t *primeiro = (BlockLink_t *)ucHeap;
    pxEnd = (BlockLink_t *)(ucHeap + HEAP_TAM - HEAP_CAB);
    pxEnd->pxNextFreeBlock = 0;
    pxEnd->xBlockSize = 0u;
    primeiro->xBlockSize = HEAP_TAM - HEAP_CAB;
    primeiro->pxNextFreeBlock = pxEnd;
    xStart.pxNextFreeBlock = primeiro;
    xStart.xBlockSize = 0u;
    xFreeBytesRemaining = xMinimumEverFreeBytesRemaining = primeiro->xBlockSize;
}

static void heap_insere_livre(BlockLink_t *b)
{
    BlockLink_t *it = &xStart;
    while (it->pxNextFreeBlock < b) {
        it = it->pxNextFreeBlock;
    }
    if (it != &xStart && (uint8_t *)it + it->xBlockSize == (uint8_t *)b) {  /* funde antes */
        it->xBlockSize += b->xBlockSize;
        b = it;
    }
    if (it->pxNextFreeBlock != pxEnd
            && (uint8_t *)b + b->xBlockSize == (uint8_t *)it->pxNextFreeBlock) {  /* depois */
        b->xBlockSize += it->pxNextFreeBlock->xBlockSize;
        b->pxNextFreeBlock = it->pxNextFreeBlock->pxNextFreeBlock;
    } else {
        b->pxNextFreeBlock = it->pxNextFreeBlock;
    }
    if (it != b) {
        it->pxNextFreeBlock = b;
    }
}

__attribute__((noinline)) void *pvPortMalloc(uint32_t tamanho)
{
    if (tamanho == 0u || tamanho > HEAP_TAM) {
        return 0;
    }
    tamanho = (tamanho + HEAP_CAB + 7u) & ~7u;
    void *ret = 0;
    __asm volatile ("cpsid i" ::: "memory");
    if (pxEnd == 0) {
        heap_init();
    }
    BlockLink_t *ant = &xStart;
    BlockLink_t *b = xStart.pxNextFreeBlock;
    while (b != pxEnd && b->xBlockSize < tamanho) {
        ant = b;
        b = b->pxNextFreeBlock;
    }
    if (b != pxEnd) {
        ant->pxNextFreeBlock = b->pxNextFreeBlock;
        if (b->xBlockSize - tamanho > 2u * HEAP_CAB) {               /* divide */
            BlockLink_t *resto = (BlockLink_t *)((uint8_t *)b + tamanho);
            resto->xBlockSize = b->xBlockSize - tamanho;
            b->xBlockSize = tamanho;
            heap_insere_livre(resto);
        }
        xFreeBytesRemaining -= b->xBlockSize;
        if (xFreeBytesRemaining < xMinimumEverFreeBytesRemaining) {
            xMinimumEverFreeBytesRemaining = xFreeBytesRemaining;
        }
        b->xBlockSize |= HEAP_EM_USO;
        b->pxNextFreeBlock = 0;
        ++xNumberOfSuccessfulAllocations;
        ret = (uint8_t *)b + HEAP_CAB;
    }
    __asm volatile ("cpsie i" ::: "memory");
    return ret;
}

__attribute__((noinline)) void vPortFree(void *p)
{
    if (p == 0) {
        return;
    }
    BlockLink_t *b = (BlockLink_t *)((uint8_t *)p - HEAP_CAB);
    if (!(b->xBlockSize & HEAP_EM_USO)) {
        return;
    }
    __asm volatile ("cpsid i" ::: "memory");
    b->xBlockSize &= ~HEAP_EM_USO;
    xFreeBytesRemaining += b->xBlockSize;
    heap_insere_livre(b);
    ++xNumberOfSuccessfulFrees;
    __asm volatile ("cpsie i" ::: "memory");
}

/* Uso do heap: blocos de vida curta (controle) e, sob BUG_VAZAMENTO, um bloco
 * de 32 B a cada 500 voltas que nunca é liberado. */
static void *volatile s_longo[2];
void *volatile g_vazou;

__attribute__((noinline)) void usa_heap(void)
{
    if (s_longo[0] == 0) {
        s_longo[0] = pvPortMalloc(200u);     /* vida longa: fragmenta de leve */
        s_longo[1] = pvPortMalloc(120u);
    }
    void *a = pvPortMalloc(16u + (g_loops & 7u) * 8u);
    void *b = pvPortMalloc(48u);
    vPortFree(a);
    vPortFree(b);
    if ((g_bug & BUG_VAZAMENTO) && (g_loops % 500u) == 0u) {
        g_vazou = pvPortMalloc(32u);
    }
}

/* Executa os defeitos de execução pedidos pelo host. */
__attribute__((noinline)) void defeitos_sob_pedido(void)
{
    uint32_t pedido = g_bug;
    if (pedido & BUG_ESTOURO_VETOR) {
        static const char longo[12] = "ABCDEFGHIJK";
        copia_comando(longo, sizeof longo);
    } else {
        copia_comando_ok("ok", 2u);
    }
    if (pedido & BUG_PONTEIRO_NULO) {
        g_lido = le_milivolts(g_sensor_nulo);
    }
    if (pedido & BUG_ESTADO_INVALIDO) {
        g_estado = (estado_t)7;
    }
    if (pedido & BUG_PILHA) {
        (void)recursao(90u);
    }
    if (pedido & BUGS_UMA_VEZ) {
        __asm volatile ("cpsid i" ::: "memory");
        g_bug &= ~BUGS_UMA_VEZ;
        __asm volatile ("cpsie i" ::: "memory");
    }
}

/* ── Interrupções ──────────────────────────────────────────────────────── */
void SysTick_Handler(void)
{
    pino(1);
    g_corrida += 1000u;                     /* intrusa no RMW do principal */
    g_protegido += 1000u;
    g_sem_volatile = g_ticks;
    g_tempo_us += 1000u;
    ++g_ticks;
    ++uwTick;
    demo_watchdog_refresh();                /* DEFEITO: watchdog alimentado na interrupção */
    if (g_ticks == 200u) {
        g_ready = 1u;
        g_modo = MODO_RODANDO;
    }
    if ((g_ticks % 5u) == 0u) {
        SCB_ICSR = ICSR_PENDSVSET;          /* 2ª interrupção, a cada 5 ticks */
    }
    pino(0);
}

void PendSV_Handler(void)
{
    ++g_pendsv;
    atraso_curto();
    (void)formata_valor(g_pendsv);          /* DEFEITO: mesma função do principal */
    if (g_bug & BUG_DELAY_EM_ISR) {
        HAL_Delay(2u);                      /* DEFEITO: espera pelo SysTick dentro da ISR */
    }
    if (g_bug & BUG_TEMPESTADE_ISR) {
        SCB_ICSR = ICSR_PENDSVSET;          /* DEFEITO: re-dispara (flag não limpa) */
    }
}

void HardFault_Handler(void)
{
    g_modo = MODO_FALHA;
    for (;;) {
    }
}

void Default_Handler(void)
{
    for (;;) {
    }
}

/* ── Programa principal ────────────────────────────────────────────────── */
int main(void)
{
    g_media_bug = media_bug();              /* primeiro: a pilha ainda tem o lixo do reset */
    g_media_ok = media_ok();
    zera_vizinho();
    rtt_init();
    rtt_write("boot ok ");
    rtt_write(g_fw_version);
    rtt_write("\n");
    (void)recursao(24u);

    SYST_RVR = 16000u - 1u;                 /* 1 ms com HSI de 16 MHz (F4); 0,25 ms no H7 */
    SYST_CVR = 0u;
    SYST_CSR = 7u;                          /* clock do núcleo, interrupção, liga */

    uint32_t proximo = 1000u;
    char linha[16];
    char num[12];
    for (;;) {
        ++g_loops;
        trabalho_pesado();
        trabalho_leve();
        ocioso();
        incrementa_corrida();
        incrementa_protegido();
        (void)le_compartilhados();
        agenda_bug();
        agenda_ok();
        maquina();
        usa_heap();
        defeitos_sob_pedido();
        if (demo_i2c_envia(0x50u, g_loops) != HAL_OK) {    /* controle: retorno tratado */
            ++g_erros_i2c;
        }
        (void)demo_i2c_envia(0x51u, g_loops);              /* DEFEITO: retorno ignorado */
        if (g_pino_validacao == 1u) {
            pino_init();
            g_pino_validacao = 2u;
        }
        g_sensor.milivolts = (int32_t)(3300u + (g_loops & 0x0Fu));
        g_temp_c = 25.0f + (float)(g_loops & 0x07u) * 0.125f;
        if (g_ticks >= proximo) {
            proximo += 1000u;
            u32_texto(g_ticks, num);
            (void)formata_valor(g_loops);
            rtt_write("tick ");
            rtt_write(num);
            rtt_write("\n");
            itm_write("tick ");
            itm_write(num);
            itm_write("\n");
        }
        if (rtt_read_line(linha, sizeof linha)) {
            if (igual(linha, "ping")) {
                rtt_write("pong\n");
            } else if (igual(linha, "falha")) {
                rtt_write("falha provocada\n");
                provoca_falha();
            }
        }
        if (g_cmd == 1u) {
            provoca_falha();
        }
        (void)s_privado;
    }
}

/* ── Inicialização e tabela de vetores ─────────────────────────────────── */
extern uint32_t _sidata, _sdata, _edata, _sbss, _ebss, _estack;

void Reset_Handler(void)
{
    uint32_t *src = &_sidata;
    for (uint32_t *dst = &_sdata; dst < &_edata;) {
        *dst++ = *src++;
    }
    for (uint32_t *dst = &_sbss; dst < &_ebss;) {
        *dst++ = 0u;
    }
    (void)main();
    for (;;) {
    }
}

__attribute__((section(".isr_vector"), used))
void (*const g_vetores[16])(void) = {
    (void (*)(void))(&_estack),
    Reset_Handler,
    Default_Handler,                        /* NMI */
    HardFault_Handler,
    Default_Handler,                        /* MemManage */
    Default_Handler,                        /* BusFault */
    Default_Handler,                        /* UsageFault */
    0, 0, 0, 0,
    Default_Handler,                        /* SVCall */
    Default_Handler,                        /* DebugMon */
    0,
    PendSV_Handler,
    SysTick_Handler,
};
