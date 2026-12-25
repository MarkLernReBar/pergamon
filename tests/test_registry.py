from __future__ import annotations

from pergamon.app import create_app
from pergamon.primitive_mappers import build_primitive_mappers


async def test_registry_has_unique_providers_and_valid_capability_schemas(settings) -> None:
    app = create_app(settings)
    try:
        registry = app.state.registry
        providers = registry.all()
        assert len(providers) == 1848
        registered = {
            (adapter.provider_id, cap.id)
            for adapter in providers
            for cap in adapter.descriptor.capabilities
        }
        owned = {
            (adapter.provider_id, cap)
            for adapter in providers
            for cap in adapter.primitive_capabilities()
        }
        mapped = {
            (provider, cap)
            for provider, capabilities in build_primitive_mappers().coverage().items()
            for cap in capabilities
        }
        assert not owned & mapped
        assert owned | mapped == registered
        assert len({adapter.provider_id for adapter in providers}) == len(providers)
        for adapter in providers:
            capability_ids = [capability.id for capability in adapter.descriptor.capabilities]
            assert len(capability_ids) == len(set(capability_ids))
            for capability in adapter.descriptor.capabilities:
                schema = capability.as_schema()
                assert schema["id"] == capability.id
                assert isinstance(schema["input_schema"], dict)
    finally:
        await app.state.http.close()
        await app.state.cache.close()
