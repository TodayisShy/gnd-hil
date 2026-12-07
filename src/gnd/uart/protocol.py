import re


class PC13Protocol:
    boot = re.compile(rb"\[BOOT_OK\] STM32H743_(?:PC13|DMA)_READY\r?\n")
    pulse = ord("!")

    @classmethod
    def text(cls, events: list[tuple[int, float, int]]) -> bytes:
        return bytes(byte for _, _, byte in events if byte != cls.pulse)

    @classmethod
    def pulses(cls, events: list[tuple[int, float, int]]) -> list[float]:
        return [timestamp for _, timestamp, byte in events if byte == cls.pulse]

    def request(self, hz: int) -> tuple[bytes, re.Pattern[bytes]]:
        if type(hz) is not int or not 1 <= hz <= 20:
            raise ValueError("PC13 frequency must be an integer from 1 to 20 Hz")
        return (f"SET_HZ {hz}\n".encode("ascii"),
                re.compile(fr"(?:^|\n)OK HZ={hz}\r?\n".encode("ascii")))
