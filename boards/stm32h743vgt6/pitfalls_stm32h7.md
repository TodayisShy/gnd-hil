# STM32H743VGT6 Phase 1 diagnostics

| Symptom | Inspect |
| --- | --- |
| No serial boot marker | Verify receiver is open before reset, wiring PA9/PA10 and GND, USART1 BRR, RCC APB2ENR and the 64 MHz reset clock. |
| No physical LED edges | Read RCC_AHB4ENR, GPIOC_MODER, GPIOC_IDR, TIM6_CR1, PSC and ARR. Check IRQ54 and the update flag. |
| Frequency is half of requested | Compare both transitions per period against the timer update rate. Check PSC and ARR off-by-one and clock dividers. |
| Probe disappears | Check target power and SWD wiring. Preserve PA13/PA14 and PWR_CR3. |
| Flash sector erase times out | Allow the backend to release the probe, run commander ELF load and reattach. Keep UART capture live through reset. |

The board registry supplies named registers, memory ranges, and profiles through `BoardFacts`. Add extra profiles in a board's YAML and register measurement primitives independently.
