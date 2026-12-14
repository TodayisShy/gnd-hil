from gnd.recipes.policy import policy_for


def build(cfg, source, recorder, *, clean_dir=None):
    return policy_for(cfg).build(cfg, source, recorder, clean_dir=clean_dir)
