"""Keep every diagnostic case in its dedicated positive admission scope."""


def suite_for(action):
    if action=='watcher':
        from diagnostic_watcher import Watcher
        return Watcher
    if action=='temporal':
        from diagnostic_temporal import Temporal
        return Temporal
    if action=='seed':
        from diagnostic_seed import Seed
        return Seed
    if action=='seedrace':
        from diagnostic_seed import SeedRace
        return SeedRace
    if action=='migration':
        from diagnostic_migration import Migration
        return Migration
    if action=='lifespan':
        from diagnostic_lifespan import Lifespan
        return Lifespan
    raise ValueError(f'Unsupported diagnostic action {action}')
