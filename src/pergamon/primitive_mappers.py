from __future__ import annotations

from pergamon.primitive_utils import PrimitiveMapperRegistry


def build_primitive_mappers() -> PrimitiveMapperRegistry:
    registry = PrimitiveMapperRegistry()

    from pergamon import (
        mappers_government,
        mappers_jobs,
        mappers_lifescience,
        mappers_opendata,
        mappers_scholarly,
        mappers_web,
    )

    mappers_scholarly.register(registry)
    mappers_government.register(registry)
    mappers_jobs.register(registry)
    mappers_web.register(registry)
    mappers_opendata.register(registry)
    mappers_lifescience.register(registry)
    return registry
