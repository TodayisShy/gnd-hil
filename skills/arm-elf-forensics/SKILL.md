---
name: arm-elf-forensics
description: Use when resolving a Cortex-M address, examining an ARM ELF, or locating a buffer in a linker map.
---

# ARM ELF forensics

Use the exact deployed ELF and map. Compare file digests or build identity before matching addresses.

Use the fault PC with the Thumb bit cleared. Preserve the raw PC and LR in the diagnosis.

```text
arm-none-eabi-addr2line -a -f -C -i -e app.elf 0x08000000
arm-none-eabi-objdump -d -S app.elf
arm-none-eabi-readelf -W -h -S -l -s app.elf
```
Find the symbol in `app.map`. Validate its VMA, size and section against the linker script and the board's memory map. Check load versus run addresses for relocated data.

Prefer `diagnose_target` with `fault_context` or `map_summary` when investigating the live deployment.
