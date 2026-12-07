from gnd.probe.cli_backend import Stm32CliBackend
from gnd.probe.pyocd_backend import PyOcdBackend

BACKENDS = {"pyocd": PyOcdBackend, "stm32-cli": Stm32CliBackend}
