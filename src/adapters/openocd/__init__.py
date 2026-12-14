"""OpenOCD (servidor TCL) como caminho de depuração — base para alvos ESP32.

Nada aqui foi validado em hardware; ver docs/esp32_escopo.md.
"""

from adapters.openocd.launcher import OpenOcdProcess, find_openocd, launch_openocd
from adapters.openocd.memory import OpenOcdMemory
from adapters.openocd.tcl import DEFAULT_TCL_PORT, OpenOcdError, OpenOcdTcl

__all__ = [
    "DEFAULT_TCL_PORT", "OpenOcdError", "OpenOcdMemory", "OpenOcdProcess", "OpenOcdTcl",
    "find_openocd", "launch_openocd",
]
