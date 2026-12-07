#include "board_config.h"
#include "hil_mailbox.h"
#include "stm32h743_regs.h"

void *memcpy(void *destination, const void *source, unsigned long length)
{
    uint8_t *dst = (uint8_t *)destination;
    const uint8_t *src = (const uint8_t *)source;
    while (length-- != 0U) {
        *dst++ = *src++;
    }
    return destination;
}

void abort(void)
{
    for (;;) {
    }
}

static volatile uint32_t target_hz = 2U;
static volatile uint32_t led_high = 0U;
static char command_buffer[32];
static uint32_t command_length = 0U;
static uint32_t command_overflow = 0U;

#define UART_RX_BUFFER_SIZE 64U
#define UART_RX_MASK (UART_RX_BUFFER_SIZE - 1U)
#define UART_RX_ERROR 0x100U

static volatile uint16_t uart_rx_buffer[UART_RX_BUFFER_SIZE];
static volatile uint32_t uart_rx_head;
static volatile uint32_t uart_rx_tail;
static uint32_t uart_rx_discard_line;

static void peripheral_clock_barrier(void)
{
    __asm volatile("dsb" ::: "memory");
}

static void uart_putc(char value)
{
    for (;;) {
        while ((USART1->ISR & USART_ISR_TXE_TXFNF) == 0U) {
        }
        /* TIM6 also writes TDR, so recheck it while interrupts are masked. */
        __asm volatile("cpsid i" ::: "memory");
        if ((USART1->ISR & USART_ISR_TXE_TXFNF) != 0U) {
            USART1->TDR = (uint32_t)(uint8_t)value;
            __asm volatile("cpsie i" ::: "memory");
            return;
        }
        __asm volatile("cpsie i" ::: "memory");
    }
}

static void uart_write(const char *text)
{
    while (*text != '\0') {
        uart_putc(*text++);
    }
}

static void gpio_init(void)
{
    RCC_EN->AHB4ENR |= RCC_AHB4_GPIOCEN | RCC_AHB4_GPIOAEN;
    peripheral_clock_barrier();
    GPIOC->MODER = (GPIOC->MODER & ~(3UL << (BOARD_LED_PIN * 2U))) |
                   (1UL << (BOARD_LED_PIN * 2U));
    GPIOC->BSRR = BOARD_LED_MASK << 16U;
}

static void usart1_init(void)
{
    uint32_t moder = GPIOA->MODER;
    uint32_t afrh = GPIOA->AFR[1];
    RCC_EN->APB2ENR |= RCC_APB2_USART1EN;
    peripheral_clock_barrier();
    moder &= ~((3UL << (BOARD_USART_TX_PIN * 2U)) |
               (3UL << (BOARD_USART_RX_PIN * 2U)));
    moder |= (2UL << (BOARD_USART_TX_PIN * 2U)) |
             (2UL << (BOARD_USART_RX_PIN * 2U));
    GPIOA->MODER = moder;
    afrh &= ~((0xFUL << ((BOARD_USART_TX_PIN - 8U) * 4U)) |
              (0xFUL << ((BOARD_USART_RX_PIN - 8U) * 4U)));
    afrh |= (BOARD_USART_AF << ((BOARD_USART_TX_PIN - 8U) * 4U)) |
            (BOARD_USART_AF << ((BOARD_USART_RX_PIN - 8U) * 4U));
    GPIOA->AFR[1] = afrh;
    USART1->BRR = BOARD_CORE_CLOCK_HZ / BOARD_UART_BAUDRATE;
    USART1->ICR = USART_ISR_RX_ERRORS;
    USART1->CR3 = USART_CR3_EIE;
    USART1->CR1 = USART_CR1_TE | USART_CR1_RE | USART_CR1_UE | USART_CR1_RXNEIE_RXFNEIE;
    NVIC_ISER1 = (1UL << (37U - 32U));
}

static void tim6_set_frequency(uint32_t hz)
{
    const uint32_t tick_hz = 10000U;
    const uint32_t half_period_hz = hz * LED_TRANSITIONS_PER_PERIOD;
    uint32_t cr1 = TIM6->CR1;
    TIM6->CR1 = cr1 & ~TIM_CR1_CEN;
    TIM6->PSC = (BOARD_CORE_CLOCK_HZ / tick_hz) - 1U;
    TIM6->ARR = ((tick_hz + half_period_hz / 2U) / half_period_hz) - 1U;
    TIM6->CNT = 0U;
    TIM6->EGR = TIM_EGR_UG;
    TIM6->SR = 0U;
    TIM6->CR1 = cr1;
}

static void tim6_init(void)
{
    RCC_EN->APB1LENR |= RCC_APB1L_TIM6EN;
    peripheral_clock_barrier();
    tim6_set_frequency(target_hz);
    TIM6->CNT = 0U;
    TIM6->EGR = TIM_EGR_UG;
    TIM6->SR = 0U;
    TIM6->DIER = TIM_DIER_UIE;
    TIM6->CR1 = TIM_CR1_ARPE | TIM_CR1_CEN;
    NVIC_ISER1 = (1UL << (54U - 32U));
}

uint32_t hil_mailbox_handle_command(uint32_t cmd_id, uint32_t arg0, uint32_t arg1)
{
    if (cmd_id != HIL_CMD_SET_HZ) {
        return HIL_STATUS_UNSUPPORTED_CMD;
    }
    if (arg0 < 1U || arg0 > 20U || arg1 != 0U) {
        return HIL_STATUS_INVALID_ARG;
    }
    target_hz = arg0;
    tim6_set_frequency(target_hz);
    return HIL_STATUS_OK;
}

static void parse_command(void)
{
    uint32_t value = 0U;
    uint32_t index = 7U;
    if (command_length < 8U || command_buffer[0] != 'S' ||
        command_buffer[1] != 'E' || command_buffer[2] != 'T' ||
        command_buffer[3] != '_' || command_buffer[4] != 'H' ||
        command_buffer[5] != 'Z' || command_buffer[6] != ' ') {
        uart_write("ERR RANGE\n");
        return;
    }
    while (index < command_length && value <= 20U && command_buffer[index] >= '0' &&
           command_buffer[index] <= '9') {
        value = value * 10U + (uint32_t)(command_buffer[index] - '0');
        ++index;
    }
    if (index != command_length ||
        hil_mailbox_handle_command(HIL_CMD_SET_HZ, value, 0U) != HIL_STATUS_OK) {
        uart_write("ERR RANGE\n");
        return;
    }
    uart_write("OK HZ=");
    if (target_hz < 10U) {
        uart_putc((char)('0' + (char)target_hz));
    } else {
        uart_putc((char)('0' + (char)(target_hz / 10U)));
        uart_putc((char)('0' + (char)(target_hz % 10U)));
    }
    uart_putc('\n');
}

static void uart_rx_push(uint16_t value)
{
    const uint32_t end_of_line = value == '\n' || value == '\r';
    if (uart_rx_discard_line) {
        uart_rx_discard_line = !end_of_line;
        return;
    }

    const uint32_t head = uart_rx_head;
    const uint32_t next = (head + 1U) & UART_RX_MASK;
    const uint32_t tail = uart_rx_tail;
    /* Reserve a slot for the error marker when incoming bytes fill the ring. */
    if (value == UART_RX_ERROR || next == tail || ((next + 1U) & UART_RX_MASK) == tail) {
        uart_rx_discard_line = !end_of_line;
        value = UART_RX_ERROR;
    }
    if (next != tail) {
        uart_rx_buffer[head] = value;
        uart_rx_head = next;
    }
}

void USART1_IRQHandler(void)
{
    for (;;) {
        const uint32_t status = USART1->ISR;
        const uint32_t errors = status & USART_ISR_RX_ERRORS;
        const uint32_t rx_ready = status & USART_ISR_RXNE_RXFNE;
        if (errors != 0U) {
            if (rx_ready != 0U) {
                (void)USART1->RDR;
            }
            USART1->ICR = errors;
            uart_rx_push(UART_RX_ERROR);
        } else if (rx_ready != 0U) {
            uart_rx_push((uint8_t)USART1->RDR);
        } else {
            return;
        }
    }
}

static void uart_poll(void)
{
    /* Bound the work per poll so a busy UART cannot starve the mailbox. */
    for (uint32_t remaining = UART_RX_BUFFER_SIZE;
         remaining != 0U && uart_rx_tail != uart_rx_head; --remaining) {
        const uint32_t tail = uart_rx_tail;
        const uint16_t value = uart_rx_buffer[tail];
        uart_rx_tail = (tail + 1U) & UART_RX_MASK;
        if (value == UART_RX_ERROR) {
            command_length = 0U;
            command_overflow = 0U;
            continue;
        }
        if (value == '\n' || value == '\r') {
            command_buffer[command_length] = '\0';
            if (!command_overflow && command_length != 0U) {
                parse_command();
            }
            command_length = 0U;
            command_overflow = 0U;
        } else if (command_overflow) {
            continue;
        } else if (command_length < (sizeof(command_buffer) - 1U)) {
            command_buffer[command_length++] = (char)value;
        } else {
            command_overflow = 1U;
            uart_write("ERR RANGE\n");
        }
    }
}

void TIM6_DAC_IRQHandler(void)
{
    if ((TIM6->SR & TIM_SR_UIF) != 0U) {
        TIM6->SR = 0U;
        led_high ^= 1U;
        if (led_high != 0U) {
            GPIOC->BSRR = BOARD_LED_MASK;
            if ((USART1->ISR & USART_ISR_TXE_TXFNF) != 0U) {
                USART1->TDR = (uint32_t)'!';
            }
        } else {
            GPIOC->BSRR = BOARD_LED_MASK << 16U;
        }
    }
}

int main(void)
{
    hil_mailbox_init();
    gpio_init();
    usart1_init();
    uart_write("[BOOT_OK] STM32H743_PC13_READY\n");
    tim6_init();
    for (;;) {
        hil_mailbox_poll();
        uart_poll();
    }
}
