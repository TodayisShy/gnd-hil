def classify_mcu(snapshots: list[dict]) -> str:
    registers = [shot.get("registers", {}) for shot in snapshots]
    for regs in registers:
        xpsr = regs.get("xPSR", 0)
        if xpsr & 0x1FF in (3, 4, 5, 6):
            return "MCU_HARDFAULT"
    if len(snapshots) >= 2 and all(shot.get("thumb_self_branch") for shot in snapshots):
        if len({item.get("PC") for item in registers}) == 1:
            return "STUCK_IN_LOOP"
    return "TIMEOUT_SILENT"
