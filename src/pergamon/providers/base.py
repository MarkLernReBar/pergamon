from __future__ import annotations

from abc import ABC, abstractmethod

from pydantic import BaseModel

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor


class EmptyOptions(BaseModel):
    pass


class SourceAdapter(ABC):
    provider_id: str
    cacheable: bool = True
    discovery_hosts: tuple[str, ...] = ()
    descriptor: ProviderDescriptor

    def __init__(self) -> None:
        self.descriptor = self.describe()

    @abstractmethod
    def describe(self) -> ProviderDescriptor:
        raise NotImplementedError

    def check_configuration(self) -> None:
        """Raise ProviderNotConfigured for missing local settings before any network call."""
        return None

    def configured_options(self) -> dict[str, list[str]]:
        """Available aliases for a configured source family, without exposing host settings."""
        return {}

    def primitive_capabilities(self) -> set[str]:
        return set()

    def capability(self, capability_id: str) -> CapabilityDescriptor:
        for capability in self.descriptor.capabilities:
            if capability.id == capability_id:
                return capability
        raise KeyError(capability_id)

    @abstractmethod
    async def execute(
        self,
        capability_id: str,
        options: BaseModel,
        *,
        request_id: str,
    ) -> AdapterResult:
        raise NotImplementedError
