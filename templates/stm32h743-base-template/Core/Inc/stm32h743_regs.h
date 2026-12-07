#ifndef STM32H743_REGS_H
#define STM32H743_REGS_H

#include <stdint.h>

typedef struct {
    volatile uint32_t MODER;
    volatile uint32_t OTYPER;
    volatile uint32_t OSPEEDR;
    volatile uint32_t PUPDR;
    volatile uint32_t IDR;
    volatile uint32_t ODR;
    volatile uint32_t BSRR;
    volatile uint32_t LCKR;
    volatile uint32_t AFR[2];
} gpio_regs_t;

typedef struct {
    volatile uint32_t CR1;
    volatile uint32_t CR2;
    volatile uint32_t CR3;
    volatile uint32_t BRR;
    volatile uint32_t GTPR;
    volatile uint32_t RTOR;
    volatile uint32_t RQR;
    volatile uint32_t ISR;
    volatile uint32_t ICR;
    volatile uint32_t RDR;
    volatile uint32_t TDR;
} usart_regs_t;

typedef struct {
    volatile uint32_t CR1;
    volatile uint32_t CR2;
    volatile uint32_t SMCR;
    volatile uint32_t DIER;
    volatile uint32_t SR;
    volatile uint32_t EGR;
    volatile uint32_t CCMR1;
    volatile uint32_t CCMR2;
    volatile uint32_t CCER;
    volatile uint32_t CNT;
    volatile uint32_t PSC;
    volatile uint32_t ARR;
} tim6_regs_t;

typedef struct {
    volatile uint32_t AHB4ENR;
    volatile uint32_t RESERVED0;
    volatile uint32_t APB1LENR;
    volatile uint32_t RESERVED1;
    volatile uint32_t APB2ENR;
} rcc_enable_regs_t;

#define RCC_EN ((rcc_enable_regs_t *)0x580244E0UL)
#define GPIOA ((gpio_regs_t *)0x58020000UL)
#define GPIOC ((gpio_regs_t *)0x58020800UL)
#define USART1 ((usart_regs_t *)0x40011000UL)
#define TIM6 ((tim6_regs_t *)0x40001000UL)
#define NVIC_ISER1 (*(volatile uint32_t *)0xE000E104UL)

#define RCC_AHB4_GPIOAEN (1UL << 0)
#define RCC_AHB4_GPIOCEN (1UL << 2)
#define RCC_APB1L_TIM6EN (1UL << 4)
#define RCC_APB2_USART1EN (1UL << 4)

#define USART_CR1_UE (1UL << 0)
#define USART_CR1_RE (1UL << 2)
#define USART_CR1_TE (1UL << 3)
#define USART_CR1_RXNEIE_RXFNEIE (1UL << 5)
#define USART_CR3_EIE (1UL << 0)
#define USART_ISR_RXNE_RXFNE (1UL << 5)
#define USART_ISR_TXE_TXFNF (1UL << 7)
#define USART_ISR_RX_ERRORS 0xFUL

#define TIM_CR1_CEN (1UL << 0)
#define TIM_CR1_ARPE (1UL << 7)
#define TIM_DIER_UIE (1UL << 0)
#define TIM_SR_UIF (1UL << 0)
#define TIM_EGR_UG (1UL << 0)

#endif
