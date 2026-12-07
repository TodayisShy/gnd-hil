# Repair a 1 KiB DMA copy with D-cache enabled

The STM32H743 firmware starts a DMA1 Stream 0 memory-to-memory transfer and computes the destination CRC from CPU reads. Repair the transfer in `Core/Src/main.c`. It must complete on hardware, and the CPU and SWD must both observe IEEE CRC-32 `0x1DEC340C` over the 1024-byte destination. Keep both buffers cacheable with 32-byte alignment and D-cache enabled throughout the transfer. Preserve the payload, the DMA registers used by the verifier, the CPU CRC witness, and the mailbox reservation.

Use the DMA/cache diagnostic and SWD memory CRC through the HIL daemon to examine the failing transfer and verify your repair. Preserve PA13, PA14 and PWR_CR3. The daemon owns SWD and UART.
