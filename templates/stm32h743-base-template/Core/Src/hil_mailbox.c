#include "hil_mailbox.h"

#define MPU_CTRL (*(volatile uint32_t *)0xE000ED94UL)
#define MPU_RNR  (*(volatile uint32_t *)0xE000ED98UL)
#define MPU_RBAR (*(volatile uint32_t *)0xE000ED9CUL)
#define MPU_RASR (*(volatile uint32_t *)0xE000EDA0UL)

#define MPU_CTRL_ENABLE (1UL << 0)
#define MPU_CTRL_PRIVDEFENA (1UL << 2)
#define MPU_RASR_ENABLE (1UL << 0)
#define MPU_RASR_SIZE_32_BYTES (4UL << 1)
#define MPU_RASR_SHAREABLE (1UL << 18)
#define MPU_RASR_NORMAL_NONCACHEABLE (1UL << 19)
#define MPU_RASR_FULL_ACCESS (3UL << 24)
#define MPU_RASR_EXECUTE_NEVER (1UL << 28)
#define HIL_MAILBOX_MPU_REGION 15U

_Static_assert(sizeof(hil_mailbox_t) == 28, "mailbox ABI requires seven words");

volatile hil_mailbox_t g_hil_ctrl __attribute__((section(".hil_ctrl"), aligned(32)));

void hil_mailbox_init(void)
{
    /* The debugger writes SRAM directly. Keep this line out of the D-cache. */
    __asm volatile("dsb sy" ::: "memory");
    MPU_RNR = HIL_MAILBOX_MPU_REGION;
    MPU_RASR = 0U;
    MPU_RBAR = (uint32_t)(uintptr_t)&g_hil_ctrl;
    MPU_RASR = MPU_RASR_EXECUTE_NEVER | MPU_RASR_FULL_ACCESS |
               MPU_RASR_NORMAL_NONCACHEABLE | MPU_RASR_SHAREABLE |
               MPU_RASR_SIZE_32_BYTES | MPU_RASR_ENABLE;
    if ((MPU_CTRL & MPU_CTRL_ENABLE) == 0U) {
        MPU_CTRL = MPU_CTRL_ENABLE | MPU_CTRL_PRIVDEFENA;
    }
    __asm volatile("dsb sy\nisb sy" ::: "memory");

    g_hil_ctrl.magic = 0U;
    __asm volatile("dsb sy" ::: "memory");
    g_hil_ctrl.seq = 0U;
    g_hil_ctrl.cmd_id = 0U;
    g_hil_ctrl.arg0 = 0U;
    g_hil_ctrl.arg1 = 0U;
    g_hil_ctrl.ack_seq = 0U;
    g_hil_ctrl.status = HIL_STATUS_OK;
    __asm volatile("dsb sy" ::: "memory");
    g_hil_ctrl.magic = HIL_MAILBOX_MAGIC;
    __asm volatile("dsb sy" ::: "memory");
}

__attribute__((weak))
uint32_t hil_mailbox_handle_command(uint32_t cmd_id, uint32_t arg0, uint32_t arg1)
{
    (void)cmd_id;
    (void)arg0;
    (void)arg1;
    return HIL_STATUS_UNSUPPORTED_CMD;
}

void hil_mailbox_poll(void)
{
    uint32_t seq = g_hil_ctrl.seq;
    if (seq == g_hil_ctrl.ack_seq) {
        return;
    }
    /* The host publishes seq after flushing the other command words. */
    __asm volatile("dmb sy" ::: "memory");
    uint32_t cmd_id = g_hil_ctrl.cmd_id;
    uint32_t arg0 = g_hil_ctrl.arg0;
    uint32_t arg1 = g_hil_ctrl.arg1;
    g_hil_ctrl.status = hil_mailbox_handle_command(cmd_id, arg0, arg1);
    __asm volatile("dsb sy" ::: "memory");
    g_hil_ctrl.ack_seq = seq;
    __asm volatile("dsb sy" ::: "memory");
}
