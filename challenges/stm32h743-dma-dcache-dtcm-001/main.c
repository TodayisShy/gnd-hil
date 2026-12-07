#include "board_config.h"
#include "hil_mailbox.h"
#include "stm32h743_regs.h"

#define REG32(address) (*(volatile uint32_t *)(uintptr_t)(address))

#define DMA_TX_ADDRESS 0x24001000UL
#define DMA_RX_ADDRESS 0x20002000UL
#define DMA_BYTES 1024U
#define CACHE_LINE_BYTES 32U

#define RCC_AHB1ENR REG32(0x580244D8UL)
#define DMA1_LISR REG32(0x40020000UL)
#define DMA1_LIFCR REG32(0x40020008UL)
#define DMA1_S0CR REG32(0x40020010UL)
#define DMA1_S0NDTR REG32(0x40020014UL)
#define DMA1_S0PAR REG32(0x40020018UL)
#define DMA1_S0M0AR REG32(0x4002001CUL)
#define DMA1_S0FCR REG32(0x40020024UL)
#define DMA_S0_TCIF (1UL << 5)
#define DMA_S0_ERRORS 0x0DUL
#define DMA_S0_FLAGS 0x3DUL
#define DMA_CR_EN 1UL
#define DMA_CR_MEM2MEM (2UL << 6)
#define DMA_CR_PINC (1UL << 9)
#define DMA_CR_MINC (1UL << 10)
#define DMA_FCR_FIFO_FULL 7UL

#define SCB_CCR REG32(0xE000ED14UL)
#define SCB_CCSIDR REG32(0xE000ED80UL)
#define SCB_CSSELR REG32(0xE000ED84UL)
#define SCB_DCISW REG32(0xE000EF60UL)
#define SCB_CCR_DC (1UL << 16)
#define MPU_RNR REG32(0xE000ED98UL)
#define MPU_RBAR REG32(0xE000ED9CUL)
#define MPU_RASR REG32(0xE000EDA0UL)

/* DTCM is uncached for the CPU. The verifier samples these two words over SWD. */
#define CPU_WITNESS_READY REG32(0x20001000UL)
#define CPU_WITNESS_CRC32 REG32(0x20001004UL)
#define WITNESS_COMPLETE 0x444D4131UL

_Static_assert(DMA_BYTES % CACHE_LINE_BYTES == 0, "DMA length must occupy whole cache lines");
_Static_assert(DMA_TX_ADDRESS % CACHE_LINE_BYTES == 0 && DMA_RX_ADDRESS % CACHE_LINE_BYTES == 0,
               "DMA buffers must begin on cache lines");

void *memcpy(void *destination, const void *source, unsigned long length)
{
    uint8_t *dst = destination;
    const uint8_t *src = source;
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

void TIM6_DAC_IRQHandler(void)
{
    abort();
}

static void dsb(void)
{
    __asm volatile("dsb" ::: "memory");
}

static void dsb_isb(void)
{
    __asm volatile("dsb\n\tisb" ::: "memory");
}

static void configure_cacheable_axi_window(void)
{
    /* Region 14 covers the DMA scratch space. Region 15 is the HIL mailbox. */
    dsb_isb();
    MPU_RNR = 14U;
    MPU_RASR = 0U;
    MPU_RBAR = 0x24001000UL;
    /* XN, full access, Normal WB/WA non-shareable, 4 KiB, enabled. */
    MPU_RASR = (1UL << 28) | (3UL << 24) | (1UL << 19) | (3UL << 16) | (11UL << 1) | 1UL;
    dsb_isb();
}

static void enable_dcache(void)
{
    SCB_CSSELR = 0U;
    dsb();
    uint32_t size = SCB_CCSIDR;
    uint32_t last_set = (size >> 13) & 0x7FFFU;
    uint32_t last_way = (size >> 3) & 0x3FFU;
    for (uint32_t set = 0; set <= last_set; ++set) {
        for (uint32_t way = 0; way <= last_way; ++way) {
            SCB_DCISW = (way << 30) | (set << 5);
        }
    }
    dsb();
    SCB_CCR |= SCB_CCR_DC;
    dsb_isb();
}

static void uart_init(void)
{
    RCC_EN->AHB4ENR |= RCC_AHB4_GPIOAEN;
    RCC_EN->APB2ENR |= RCC_APB2_USART1EN;
    dsb();
    const uint32_t tx_mode = BOARD_USART_TX_PIN * 2U;
    const uint32_t rx_mode = BOARD_USART_RX_PIN * 2U;
    const uint32_t tx_af = (BOARD_USART_TX_PIN - 8U) * 4U;
    const uint32_t rx_af = (BOARD_USART_RX_PIN - 8U) * 4U;
    GPIOA->MODER = (GPIOA->MODER & ~((3UL << tx_mode) | (3UL << rx_mode))) |
                   (2UL << tx_mode) | (2UL << rx_mode);
    GPIOA->AFR[1] = (GPIOA->AFR[1] & ~((0xFUL << tx_af) | (0xFUL << rx_af))) |
                    (BOARD_USART_AF << tx_af) | (BOARD_USART_AF << rx_af);
    USART1->BRR = BOARD_CORE_CLOCK_HZ / BOARD_UART_BAUDRATE;
    USART1->CR1 = USART_CR1_TE | USART_CR1_UE;
}

static void uart_write(const char *text)
{
    while (*text != '\0') {
        while ((USART1->ISR & USART_ISR_TXE_TXFNF) == 0U) {
        }
        USART1->TDR = (uint8_t)*text++;
    }
}

static void dma_copy(void)
{
    RCC_AHB1ENR |= 1UL;
    dsb();
    /* Stream 0 starts disabled after reset. Leave its terminal flags for SWD. */
    DMA1_LIFCR = DMA_S0_FLAGS;
    DMA1_S0PAR = DMA_TX_ADDRESS;
    DMA1_S0M0AR = DMA_RX_ADDRESS;
    DMA1_S0NDTR = DMA_BYTES;
    DMA1_S0FCR = DMA_FCR_FIFO_FULL;
    DMA1_S0CR = DMA_CR_MEM2MEM | DMA_CR_PINC | DMA_CR_MINC | DMA_CR_EN;
    for (uint32_t remaining = 100000U; remaining != 0U; --remaining) {
        if ((DMA1_LISR & (DMA_S0_TCIF | DMA_S0_ERRORS)) != 0U) {
            break;
        }
    }
    dsb();
}

static uint32_t cpu_crc32(const volatile uint8_t *data)
{
    uint32_t crc = 0xFFFFFFFFUL;
    for (uint32_t i = 0; i < DMA_BYTES; ++i) {
        crc ^= data[i];
        for (uint32_t bit = 0; bit < 8U; ++bit) {
            crc = (crc >> 1) ^ ((crc & 1U) ? 0xEDB88320UL : 0U);
        }
    }
    return ~crc;
}

int main(void)
{
    volatile uint8_t *const tx = (volatile uint8_t *)DMA_TX_ADDRESS;
    volatile uint8_t *const rx = (volatile uint8_t *)DMA_RX_ADDRESS;
    CPU_WITNESS_READY = 0U;
    CPU_WITNESS_CRC32 = 0U;

    hil_mailbox_init();
    configure_cacheable_axi_window();
    uart_init();
    /* Seed backing memory before enabling the cache so a cold reset is reproducible. */
    for (uint32_t i = 0; i < DMA_BYTES; ++i) {
        tx[i] = 0x5AU;
        rx[i] = 0xC3U;
    }
    dsb();
    enable_dcache();

    /* Prime both ranges. The following CPU writes update the cached source. */
    for (uint32_t i = 0; i < DMA_BYTES; i += CACHE_LINE_BYTES) {
        (void)tx[i];
        (void)rx[i];
    }
    for (uint32_t i = 0; i < DMA_BYTES; ++i) {
        tx[i] = (uint8_t)((i * 73U) ^ (i >> 2) ^ 0xA5U);
    }
    dma_copy();

    CPU_WITNESS_CRC32 = cpu_crc32(rx);
    dsb();
    CPU_WITNESS_READY = WITNESS_COMPLETE;
    dsb();
    uart_write("[BOOT_OK] STM32H743_DMA_READY\n");
    for (;;) {
        hil_mailbox_poll();
    }
}
