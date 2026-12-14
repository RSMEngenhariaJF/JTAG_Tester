/*
 * Firmware de demonstração com FreeRTOS (firmware_demo/rtos) para validar a
 * análise de RTOS do JTAG_Tester (bloco "Firmware — RTOS (FreeRTOS)").
 *
 * Roda no NUCLEO-F446RE (16 MHz, HSI) e no NUCLEO-H753ZI (64 MHz, HSI): só usa
 * o núcleo. Tarefas e defeitos plantados (ligados pelo host em g_bug_rtos):
 *   - sensor e comms (prioridade 2) usam os mutexes A e B; com RTOS_DEADLOCK,
 *     comms pega na ordem inversa (B depois A) e as duas travam para sempre;
 *   - baixa (1) e alta (3) dividem um semáforo binário usado como trava (sem
 *     herança de prioridade); com RTOS_INVERSAO, media (2) ocupa a CPU 60 ms e
 *     a alta espera a baixa, que não roda: inversão de prioridade;
 *   - estouro (1, pilha de 128 palavras): com RTOS_PILHA a recursão quase enche
 *     a pilha (marca d'água baixa);
 *   - vazador (1): aloca 48 B a cada 100 ms; com RTOS_VAZAMENTO não libera.
 * Medidas do próprio firmware (para conferir o software): g_espera_alta_max_ms,
 * contadores de ciclos de cada tarefa.
 */
#include <stddef.h>
#include <stdint.h>

#include "FreeRTOS.h"
#include "semphr.h"
#include "task.h"

#define RTOS_DEADLOCK   (1u << 0)
#define RTOS_INVERSAO   (1u << 1)
#define RTOS_PILHA      (1u << 2)
#define RTOS_VAZAMENTO  (1u << 3)

#define SCB_CPUID  (*(volatile uint32_t *)0xE000ED00u)

uint32_t SystemCoreClock = 16000000u;
volatile uint32_t g_assert_linha;
volatile uint32_t g_bug_rtos;
volatile uint32_t g_ciclos_sensor, g_ciclos_comms, g_ciclos_baixa, g_ciclos_alta, g_ciclos_media;
volatile uint32_t g_ciclos_estouro, g_ciclos_vazador;
volatile uint32_t g_espera_alta_ms, g_espera_alta_max_ms;
volatile uint32_t g_profundidade;
void *volatile g_vazou;

static SemaphoreHandle_t s_mutex_a;
static SemaphoreHandle_t s_mutex_b;
static SemaphoreHandle_t s_trava;                 /* semáforo binário (sem herança) */

/* ── Biblioteca mínima (sem libc) ──────────────────────────────────────── */
__attribute__((optimize("no-tree-loop-distribute-patterns")))
void *memset(void *d, int c, size_t n)
{
    uint8_t *p = d;
    while (n--) {
        *p++ = (uint8_t)c;
    }
    return d;
}

__attribute__((optimize("no-tree-loop-distribute-patterns")))
void *memcpy(void *d, const void *s, size_t n)
{
    uint8_t *a = d;
    const uint8_t *b = s;
    while (n--) {
        *a++ = *b++;
    }
    return d;
}

static void ocupa_ms(uint32_t ms)
{
    TickType_t t0 = xTaskGetTickCount();
    while ((xTaskGetTickCount() - t0) < pdMS_TO_TICKS(ms)) {
    }
}

/* ── Deadlock: ordem de travamento ─────────────────────────────────────── */
static void tarefa_sensor(void *arg)
{
    (void)arg;
    for (;;) {
        xSemaphoreTake(s_mutex_a, portMAX_DELAY);
        vTaskDelay(1);
        xSemaphoreTake(s_mutex_b, portMAX_DELAY);
        ++g_ciclos_sensor;
        xSemaphoreGive(s_mutex_b);
        xSemaphoreGive(s_mutex_a);
        vTaskDelay(10);
    }
}

static void tarefa_comms(void *arg)
{
    (void)arg;
    for (;;) {
        if (g_bug_rtos & RTOS_DEADLOCK) {     /* DEFEITO: ordem B -> A */
            xSemaphoreTake(s_mutex_b, portMAX_DELAY);
            vTaskDelay(1);
            xSemaphoreTake(s_mutex_a, portMAX_DELAY);
            xSemaphoreGive(s_mutex_a);
            xSemaphoreGive(s_mutex_b);
        } else {                               /* controle: mesma ordem do sensor */
            xSemaphoreTake(s_mutex_a, portMAX_DELAY);
            vTaskDelay(1);
            xSemaphoreTake(s_mutex_b, portMAX_DELAY);
            xSemaphoreGive(s_mutex_b);
            xSemaphoreGive(s_mutex_a);
        }
        ++g_ciclos_comms;
        vTaskDelay(10);
    }
}

/* ── Inversão de prioridade ────────────────────────────────────────────── */
static void tarefa_baixa(void *arg)
{
    (void)arg;
    for (;;) {
        xSemaphoreTake(s_trava, portMAX_DELAY);
        ocupa_ms(5);
        xSemaphoreGive(s_trava);
        ++g_ciclos_baixa;
        vTaskDelay(7);
    }
}

static void tarefa_media(void *arg)
{
    (void)arg;
    for (;;) {
        if (g_bug_rtos & RTOS_INVERSAO) {
            ocupa_ms(60);                      /* DEFEITO: ocupa a CPU sem ceder */
        }
        ++g_ciclos_media;
        vTaskDelay(40);
    }
}

static void tarefa_alta(void *arg)
{
    (void)arg;
    for (;;) {
        vTaskDelay(20);
        TickType_t t0 = xTaskGetTickCount();
        xSemaphoreTake(s_trava, portMAX_DELAY);
        uint32_t espera = (uint32_t)(xTaskGetTickCount() - t0) * 1000u / configTICK_RATE_HZ;
        xSemaphoreGive(s_trava);
        g_espera_alta_ms = espera;
        if (espera > g_espera_alta_max_ms) {
            g_espera_alta_max_ms = espera;
        }
        ++g_ciclos_alta;
    }
}

/* ── Pilha de tarefa quase cheia ───────────────────────────────────────── */
__attribute__((noinline)) static uint32_t desce(uint32_t n)
{
    volatile uint32_t local[6];
    local[0] = n;
    g_profundidade = n;
    return n ? desce(n - 1u) + local[0] : 0u;
}

static void tarefa_estouro(void *arg)
{
    (void)arg;
    for (;;) {
        (void)desce((g_bug_rtos & RTOS_PILHA) ? 11u : 2u);
        ++g_ciclos_estouro;
        vTaskDelay(50);
    }
}

/* ── Vazamento de heap ─────────────────────────────────────────────────── */
static void tarefa_vazador(void *arg)
{
    (void)arg;
    for (;;) {
        void *p = pvPortMalloc(48u);
        if (g_bug_rtos & RTOS_VAZAMENTO) {
            g_vazou = p;                       /* DEFEITO: nunca libera */
        } else {
            vPortFree(p);
        }
        ++g_ciclos_vazador;
        vTaskDelay(100);
    }
}

int main(void)
{
    if (((SCB_CPUID >> 4) & 0xFFFu) == 0xC27u) {
        SystemCoreClock = 64000000u;           /* H7: HSI 64 MHz */
    }
    s_mutex_a = xSemaphoreCreateMutex();
    s_mutex_b = xSemaphoreCreateMutex();
    s_trava = xSemaphoreCreateBinary();
    xSemaphoreGive(s_trava);
    vQueueAddToRegistry(s_mutex_a, "mutex_a");
    vQueueAddToRegistry(s_mutex_b, "mutex_b");
    vQueueAddToRegistry(s_trava, "trava");

    xTaskCreate(tarefa_sensor, "sensor", 256, NULL, 2, NULL);
    xTaskCreate(tarefa_comms, "comms", 256, NULL, 2, NULL);
    xTaskCreate(tarefa_baixa, "baixa", 192, NULL, 1, NULL);
    xTaskCreate(tarefa_media, "media", 192, NULL, 2, NULL);
    xTaskCreate(tarefa_alta, "alta", 192, NULL, 3, NULL);
    xTaskCreate(tarefa_estouro, "estouro", 128, NULL, 1, NULL);
    xTaskCreate(tarefa_vazador, "vazador", 160, NULL, 1, NULL);
    vTaskStartScheduler();
    for (;;) {
    }
}

/* ── Partida e vetores ─────────────────────────────────────────────────── */
extern uint32_t _sidata, _sdata, _edata, _sbss, _ebss, _estack;
extern void vPortSVCHandler(void);
extern void xPortPendSVHandler(void);
extern void xPortSysTickHandler(void);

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

void Default_Handler(void)
{
    for (;;) {
    }
}

__attribute__((section(".isr_vector"), used))
void (*const g_vetores[16])(void) = {
    (void (*)(void))(&_estack),
    Reset_Handler,
    Default_Handler,                        /* NMI */
    Default_Handler,                        /* HardFault */
    Default_Handler,                        /* MemManage */
    Default_Handler,                        /* BusFault */
    Default_Handler,                        /* UsageFault */
    0, 0, 0, 0,
    vPortSVCHandler,
    Default_Handler,                        /* DebugMon */
    0,
    xPortPendSVHandler,
    xPortSysTickHandler,
};
