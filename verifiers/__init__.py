from . import swd_gpio_freq, swd_mem_crc, swd_reg_assert, uart_pulse_clock

REGISTRY = {
    "swd_gpio_freq": swd_gpio_freq.verify,
    "swd_mem_crc": swd_mem_crc.verify,
    "swd_reg_assert": swd_reg_assert.verify,
    "uart_pulse_clock": uart_pulse_clock.verify,
}

RESERVED = {}
