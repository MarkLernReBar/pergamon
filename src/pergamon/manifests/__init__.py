"""Declarative provider manifests shipped with Pergamon."""

from pergamon.manifest import (
    DeclarativeAdapter,
    ProviderManifest,
    build_manifest_adapters,
    load_manifests,
    model_from_schema,
)

__all__ = [
    "DeclarativeAdapter",
    "ProviderManifest",
    "build_manifest_adapters",
    "load_manifests",
    "model_from_schema",
]
