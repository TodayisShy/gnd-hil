#ifndef BOARD_CONFIG_H
#define BOARD_CONFIG_H

#include <stdint.h>

/* HSI is left at its reset default. No HSE, PLL, or PWR->CR3 writes are used. */
#define BOARD_CORE_CLOCK_HZ 64000000UL
#define BOARD_UART_BAUDRATE 115200UL

/* Default UART mapping: USART1, PA9 TX, PA10 RX, AF7. */
#define BOARD_USART_BASE 0x40011000UL
#define BOARD_USART_TX_PIN 9U
#define BOARD_USART_RX_PIN 10U
#define BOARD_USART_AF 7U

/* Alternative wiring templates. Enable one deliberately if the board uses it. */
/* USART3: PD8 TX, PD9 RX, AF7, base 0x40004800 */
/* UART4: PC10 TX, PC11 RX, AF8, base 0x40004C00 */

#define BOARD_LED_PIN 13U
#define BOARD_LED_MASK (1UL << BOARD_LED_PIN)
#define BOARD_TIM6_BASE 0x40001000UL
#define LED_TRANSITIONS_PER_PERIOD 2U

#endif
