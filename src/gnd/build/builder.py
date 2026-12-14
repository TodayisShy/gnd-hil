"""Compatibility exports and policy-dispatched build entry point."""
from gnd.recipes.bench_build import REQUIRED_FLAGS, check_flags, configure_command, tool_env, validate_elf
from gnd.recipes.policy import policy_for


def build(cfg, source, recorder, *, clean_dir=None):
    return policy_for(cfg).build(cfg, source, recorder, clean_dir=clean_dir)
