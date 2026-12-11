from __future__ import annotations

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.manifest import build_manifest_adapters
from pergamon.providers import (
    business_sources,
    culture_sources,
    earth_sources,
    finance_sources,
    hiring_sources,
    knowledge_sources,
)
from pergamon.providers.base import SourceAdapter
from pergamon.providers.cms import WikidataAdapter, WikipediaAdapter, WordPressAdapter
from pergamon.providers.crossref import CrossrefAdapter
from pergamon.providers.families import ArcGISAdapter, FeedAdapter, OAIAdapter
from pergamon.providers.government import (
    ClinicalTrialsAdapter,
    FederalRegisterAdapter,
    NPIAdapter,
    OpenFDAAdapter,
    SECAdapter,
    USAspendingAdapter,
)
from pergamon.providers.hackernews import HackerNewsAdapter
from pergamon.providers.jobs import (
    AshbyAdapter,
    GreenhouseAdapter,
    LeverAdapter,
    SmartRecruitersAdapter,
    WorkableAdapter,
    WorkdayAdapter,
)
from pergamon.providers.jobs_extra import (
    BambooHRAdapter,
    BreezyAdapter,
    PinpointAdapter,
)
from pergamon.providers.lifescience import (
    AlphaFoldAdapter,
    ChEMBLAdapter,
    PubChemAdapter,
    UniProtAdapter,
)
from pergamon.providers.opendata import (
    CKANAdapter,
    DataCiteAdapter,
    GBIFAdapter,
    OpenFoodFactsAdapter,
    OpenMeteoAdapter,
    OpenTopoDataAdapter,
    SocrataAdapter,
    ZenodoAdapter,
)
from pergamon.providers.registries import GLEIFAdapter, WorldBankAdapter
from pergamon.providers.scholarly import ArxivAdapter, EuropePMCAdapter, PubMedAdapter


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    adapters: list[SourceAdapter] = [
        AlphaFoldAdapter(http),
        ArxivAdapter(http),
        ArcGISAdapter(http),
        AshbyAdapter(http),
        BambooHRAdapter(http),
        BreezyAdapter(http),
        ChEMBLAdapter(http),
        CKANAdapter(settings, http),
        DataCiteAdapter(http),
        ClinicalTrialsAdapter(http),
        CrossrefAdapter(http),
        EuropePMCAdapter(http),
        FederalRegisterAdapter(http),
        FeedAdapter(settings, http),
        GBIFAdapter(http),
        GLEIFAdapter(http),
        GreenhouseAdapter(http),
        HackerNewsAdapter(http),
        LeverAdapter(http),
        NPIAdapter(http),
        OpenFDAAdapter(settings, http),
        OpenFoodFactsAdapter(http),
        OAIAdapter(settings, http),
        OpenMeteoAdapter(http),
        OpenTopoDataAdapter(http),
        PinpointAdapter(http),
        PubChemAdapter(http),
        PubMedAdapter(http),
        SECAdapter(settings, http),
        SmartRecruitersAdapter(http),
        SocrataAdapter(settings, http),
        UniProtAdapter(http),
        USAspendingAdapter(http),
        WikidataAdapter(http),
        WikipediaAdapter(settings, http),
        WordPressAdapter(settings, http),
        WorkableAdapter(http),
        WorkdayAdapter(http),
        WorldBankAdapter(http),
        ZenodoAdapter(http),
    ]
    adapters.extend(earth_sources.build_adapters(http))
    adapters.extend(finance_sources.build_adapters(http))
    adapters.extend(business_sources.build_adapters(http))
    adapters.extend(hiring_sources.build_adapters(http))
    adapters.extend(culture_sources.build_adapters(http))
    adapters.extend(knowledge_sources.build_adapters(http))
    adapters.extend(build_manifest_adapters(http))
    return adapters
