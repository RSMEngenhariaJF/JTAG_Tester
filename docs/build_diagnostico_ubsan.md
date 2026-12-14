# Build de diagnóstico com UBSan (trap)

**Uso só na bancada. Nunca grave um build com `-fsanitize` em produto que vai para campo.**

O bloco "Análise do código-fonte C" (`TESTES_PLATAFORMA/FIRMWARE_FONTE`) aponta
*suspeitas* sem rodar o firmware. O UBSan (Undefined Behavior Sanitizer) do GCC faz o
contrário: o próprio firmware para **no instante** em que executa um comportamento
indefinido (overflow de inteiro com sinal, deslocamento inválido, divisão por zero,
índice fora do vetor de tamanho conhecido, ponteiro nulo/desalinhado, `bool`/`enum`
com valor inválido...). Usa só o arm-none-eabi-gcc que já vem com o STM32CubeIDE.

## Como montar o build

Crie uma configuração separada no STM32CubeIDE (botão direito no projeto →
*Build Configurations → Manage → New*, copiando a `Debug`) chamada `Diag_UBSan` e, em
*C/C++ Build → Settings → MCU GCC Compiler → Miscellaneous → Other flags*, acrescente:

```
-fsanitize=undefined -fsanitize-undefined-trap-on-error
```

Com `-fsanitize-undefined-trap-on-error` o GCC **não** precisa da biblioteca de runtime
do UBSan (que não existe para bare-metal): cada verificação que falha vira a instrução
`udf` (`__builtin_trap`). Conferido com o GCC 14.3 do STM32CubeIDE 2.2: o objeto não
fica com nenhum símbolo externo novo, e as verificações aparecem como `udf #255`.

Opcional, para achar mais coisa: `-fsanitize=bounds-strict` (vetores no fim de struct)
e `-fno-sanitize-recover=all` (já implícito com o trap).

Para CMake: `target_compile_options(app PRIVATE -fsanitize=undefined
-fsanitize-undefined-trap-on-error)` só no preset/config de diagnóstico.

## O que acontece quando dispara

1. `udf` → **UsageFault** com `CFSR.UNDEFINSTR = 1`. Se a UsageFault não estiver
   habilitada (`SCB->SHCSR.USGFAULTENA`, padrão do CubeMX: desligada), ela escala para
   **HardFault** (`HFSR.FORCED = 1`).
2. O firmware fica parado no handler (o `HardFault_Handler` do CubeMX é um laço).
3. Rode o bloco **"Firmware — Estado (execução, falhas, reset)"** com a opção de parar o
   núcleo ligada: ele lê CFSR/HFSR, desempilha o quadro de exceção e mostra o **PC
   empilhado como função:linha** (pelo .elf com `-g`). Essa linha é a operação com
   comportamento indefinido.

Dica: habilite a UsageFault no início do `main()` (`SCB->SHCSR |=
SCB_SHCSR_USGFAULTENA_Msk;`) para o relatório já dizer "UsageFault: instrução
indefinida" em vez de "HardFault forçada".

## Quanto custa

| Item | Efeito |
|------|--------|
| Tamanho do código | cresce; no projeto de teste (`tests/fixtures/fonte_c`, `-Og`, Cortex-M7) o `.text` foi de 112 → 192 bytes (`sensor.c`) e 88 → 154 bytes (`estado.c`), **+70 a 75 %**. Código com muita aritmética cresce mais; HAL e drivers, menos. Meça o seu com `arm-none-eabi-size`. |
| Velocidade | uma comparação e um desvio por operação verificada; laços de cálculo (filtros, PID, DSP) ficam visivelmente mais lentos. Temporizações críticas podem mudar. |
| RAM / pilha | praticamente nada (não há runtime nem mensagens). |
| Diagnóstico | o trap não diz *qual* verificação falhou, só *onde* (função:linha). Olhe a linha: em geral só há uma operação suspeita. |

Se a flash não comportar o build inteiro com UBSan, aplique só nos arquivos da
aplicação (`Core/Src`, propriedades do arquivo/pasta no CubeIDE) e deixe `Drivers/` e
`Middlewares/` sem a flag.

## Regras

- Só na bancada, em configuração própria (`Diag_UBSan`); o build de produção (`Release`)
  não deve ter nenhuma flag `-fsanitize`.
- O .elf usado pelo bloco "Estado" tem de ser **o mesmo** gravado na placa: confira
  antes com o bloco "Firmware — Identidade (flash × .elf)".
- Um trap é evidência de defeito na execução observada; a ausência de trap não prova
  ausência de defeito (só os caminhos exercitados foram verificados).
- Resultado de ferramenta não substitui revisão: registre a correção e a revisão humana
  pelo fluxo normal de qualidade do projeto.
