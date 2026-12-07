---
name: stm32h7-memory-dma
description: Use when diagnosing STM32H7 DMA transfer errors, stale memory or incorrect CRC with D-Cache enabled.
---

# STM32H7 DMA and cache

Read SCB->CCR and DMA stream addresses, status and remaining count through `diagnose_target(mode="dma_cache")`.

Check the DMA engine's bus matrix and map every buffer range. DMA1/DMA2 cannot directly access DTCM at `0x20000000` on STM32H743. Check the configured AXI or D2 SRAM range and accessibility for the specific engine.

Align DMA buffers to 32 bytes and reserve complete cache lines. Prepare destination lines before DMA when dirty data could overwrite the incoming transfer.

For a DMA read, clean source cache lines with `SCB_CleanDCache_by_Addr` before starting it. For a DMA write, invalidate the destination with `SCB_InvalidateDCache_by_Addr` after completion and before CPU reads. Observe ordering barriers and the CMSIS range contract.

Verify completion, addresses, D-Cache state and CPU/SWD CRC independently. Keep changes to minimal C/H diffs and retain hardware protection rules.
