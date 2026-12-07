#ifndef HIL_MAILBOX_H
#define HIL_MAILBOX_H

#include <stdint.h>

#define HIL_MAILBOX_MAGIC 0x474E4431UL
#define HIL_CMD_SET_HZ 1U
#define HIL_STATUS_OK 0U
#define HIL_STATUS_UNSUPPORTED_CMD 1U
#define HIL_STATUS_INVALID_ARG 2U

typedef struct {
    uint32_t magic;
    uint32_t seq;
    uint32_t cmd_id;
    uint32_t arg0;
    uint32_t arg1;
    uint32_t ack_seq;
    uint32_t status;
} hil_mailbox_t;

extern volatile hil_mailbox_t g_hil_ctrl;

/* Initialize on boot before accessing the mailbox and reserve MPU region 15. */
void hil_mailbox_init(void);
void hil_mailbox_poll(void);

/* Applications may override the default unsupported-command handler. */
uint32_t hil_mailbox_handle_command(uint32_t cmd_id, uint32_t arg0, uint32_t arg1);

#endif
