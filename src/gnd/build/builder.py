import json
import os
import re
import shlex
import subprocess
from pathlib import Path

from elftools.elf.elffile import ELFFile

from gnd.build.cache import cache_key
from gnd.config import Config
from gnd.harbor.timing import Recorder

REQUIRED_FLAGS = (
    "-mcpu=cortex-m7", "-mthumb", "-mfloat-abi=soft", "-O2", "-g",
    "-funwind-tables", "-fno-omit-frame-pointer",
)


def check_flags(argv: list[str]) -> None:
    effective_groups = (
        (r"-m(?:thumb|arm)", "-mthumb"),
        (r"-mcpu=.*", "-mcpu=cortex-m7"),
        (r"-mfloat-abi=.*", "-mfloat-abi=soft"),
        (r"-O.*", "-O2"),
        (r"-g[0-9]?", "-g"),
        (r"-f(?:no-)?unwind-tables", "-funwind-tables"),
        (r"-f(?:no-)?omit-frame-pointer", "-fno-omit-frame-pointer"),
    )
    for pattern, expected in effective_groups:
        matches = [arg for arg in argv if re.fullmatch(pattern, arg)]
        if not matches or matches[-1] != expected:
            raise ValueError(f"mandatory effective flag missing: {expected}")


def configure_command(cfg: Config, source: Path, out: Path) -> list[str]:
    tools = cfg.toolchain
    return [
        str(tools.cmake), "-S", str(source), "-B", str(out), "-G", "Ninja",
        f"-DCMAKE_MAKE_PROGRAM={tools.ninja.as_posix()}",
        f"-DCMAKE_C_COMPILER={tools.arm_none_eabi_gcc.as_posix()}",
        f"-DCMAKE_ASM_COMPILER={tools.arm_none_eabi_gcc.as_posix()}",
        f"-DCMAKE_TOOLCHAIN_FILE={(source / 'cmake/arm-none-eabi.cmake').as_posix()}",
        "-DCMAKE_BUILD_TYPE=Debug", "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
    ]


def tool_env(cfg: Config) -> dict[str, str]:
    tools = cfg.toolchain
    prefix = cfg.runtime.python_executable.parent
    dirs = [prefix / "Library/bin", tools.cmake.parent, tools.ninja.parent,
            tools.arm_none_eabi_gcc.parent]
    return {**os.environ, "PATH": os.pathsep.join([*map(str, dirs), os.environ.get("PATH", "")])}


def validate_elf(path: Path) -> None:
    with path.open("rb") as stream:
        elf = ELFFile(stream)
        if elf.header["e_machine"] != "EM_ARM" or elf.elfclass != 32:
            raise ValueError("expected an ARM 32-bit ELF")
        for section in (".isr_vector", ".debug_info", ".ARM.exidx"):
            if (item := elf.get_section_by_name(section)) is None or item["sh_size"] == 0:
                raise ValueError(f"missing ELF section: {section}")
        vector = elf.get_section_by_name(".isr_vector")
        if vector["sh_addr"] != 0x08000000:
            raise ValueError("unexpected flash vector base")
        for segment in elf.iter_segments(type="PT_LOAD"):
            if segment["p_filesz"] and not (
                0x08000000 <= segment["p_paddr"]
                and segment["p_paddr"] + segment["p_filesz"] <= 0x08100000
            ):
                raise ValueError("loadable ELF bytes lie outside board flash")
        symbols = elf.get_section_by_name(".symtab")
        if symbols is None or any(not symbols.get_symbol_by_name(name)
                                  for name in ("__exidx_start", "__exidx_end")):
            raise ValueError("missing unwind boundary symbols")


def build(cfg: Config, source: Path, recorder: Recorder, *, clean_dir: Path | None = None) -> Path:
    source = source.resolve(strict=True)
    env = tool_env(cfg)
    cc = cfg.toolchain.arm_none_eabi_gcc
    compiler = recorder.run([str(cc), "--version"], "build", env=env).stdout
    if clean_dir is None:
        key = cache_key(source, f"{cc}\n{compiler}", REQUIRED_FLAGS, f"{cfg.board}/{cfg.profile}")
        out = cfg.root / ".gnd" / "dev-build" / key
        out.mkdir(parents=True, exist_ok=True)
    else:
        out = clean_dir.resolve()
        out.mkdir(parents=True, exist_ok=False)
    if not (source / "cmake/arm-none-eabi.cmake").is_file():
        raise ValueError("missing template toolchain file")
    recorder.run(configure_command(cfg, source, out), "build", env=env)
    entries = json.loads((out / "compile_commands.json").read_text(encoding="utf-8"))
    c_units = [entry for entry in entries if Path(entry["file"]).suffix == ".c"]
    if not c_units:
        raise ValueError("no C compiler invocations")
    for entry in c_units:
        argv = entry.get("arguments") or shlex.split(entry["command"], posix=os.name != "nt")
        check_flags(argv)
    recorder.run([str(cfg.toolchain.cmake), "--build", str(out), "--target", "app"],
                 "build", env=env)
    elf = out / "app.elf"
    validate_elf(elf)
    return elf
