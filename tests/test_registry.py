from __future__ import annotations

from pergamon.app import create_app


async def test_registry_has_unique_providers_and_valid_capability_schemas(settings) -> None:
    app = create_app(settings)
    try:
        registry = app.state.registry
        providers = registry.all()
        assert len(providers) == 1433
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
