from __future__ import annotations

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.manifest import build_manifest_adapters
from pergamon.providers import (
    accounts_sources,
    advertising_archive,
    adviser_filings,
    asbestos_contractors,
    audience_sources,
    audit_firms,
    b2b_intelligence,
    benefit_providers,
    business_dynamics,
    business_sources,
    census_boundaries,
    census_business,
    census_languages,
    charter_operators,
    charters,
    city_demolition_permits,
    civic_sources,
    cms_hospital_affiliations,
    cms_owners,
    cms_quality,
    commerce_sources,
    company_sites,
    connecticut_registry,
    creator_sources,
    credit_unions,
    culture_sources,
    device_makers,
    domain_registration,
    drug_discounts,
    earth_sources,
    electric_utilities,
    email_domains,
    employer_registers,
    entertainment_sources,
    epa_facilities,
    fantasy,
    fda_inspections,
    fec_committees,
    federal_grants,
    federal_registers,
    federal_suppliers,
    fedramp,
    finance_sources,
    fleet_sales,
    food_plant_inspections,
    france_notices,
    health_centers,
    health_records,
    hiring_sources,
    hotel_operators,
    industry_directories,
    ip_company,
    job_titles,
    job_tools,
    knowledge_sources,
    lakehouse,
    layoff_notices,
    licenses_sources,
    listed_homes,
    lobbying,
    markets_sources,
    news_sources,
    nonprofit_list,
    osha_enforcement,
    osha_violations,
    private_deals,
    public_bodies,
    public_filings,
    public_procurement_bids,
    public_search_metrics,
    registration_rights,
    rental_managers,
    sales_sources,
    sam_opportunities,
    sba_loans,
    schools,
    science_sources,
    sec_form_adv,
    sec_fulltext,
    sec_revenue_screens,
    signals_sources,
    startup_directory,
    state_events,
    state_ucc_liens,
    stays,
    store_locations,
    tax_preparers,
    technographics,
    transit_sources,
    trending_searches,
    uk_company_lists,
    uk_tenders,
    us_addresses,
    us_power_plants,
    us_reports,
    uscg_vessels,
    version_docs,
    warn_notices,
    washington_bills,
    website_popularity,
    wordpress_plugins,
)
from pergamon.providers.allbiz import AllBizAdapter
from pergamon.providers.base import SourceAdapter
from pergamon.providers.careers import CareerPages
from pergamon.providers.cms import WikidataAdapter, WikipediaAdapter, WordPressAdapter
from pergamon.providers.crossref import CrossrefAdapter
from pergamon.providers.dbnomics import DBnomicsAdapter
from pergamon.providers.directories import BBBAdapter, YellowPagesAdapter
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
from pergamon.providers.hospital_costs import CMSHospitalsAdapter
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
from pergamon.providers.nonapi import (
    ConsolidatedScreeningAdapter,
    FemaFloodAdapter,
    FmcsaSaferAdapter,
    NoaaStormEventsAdapter,
    TexasComptrollerAdapter,
    TexasTDLRAdapter,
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
from pergamon.providers.portals import PortalAdapter, publishers
from pergamon.providers.registries import GLEIFAdapter, WorldBankAdapter
from pergamon.providers.scholarly import ArxivAdapter, EuropePMCAdapter, PubMedAdapter
from pergamon.providers.stac import StacAdapter
from pergamon.providers.uk_charities import OpenCharitiesAdapter


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    adapters: list[SourceAdapter] = [
        AllBizAdapter(http),
        BBBAdapter(http),
        YellowPagesAdapter(http),
        advertising_archive.AdViewsAdapter(http),
        fleet_sales.FleetSalesAdapter(http),
        trending_searches.TrendingSearchesAdapter(http),
        AlphaFoldAdapter(http),
        ArxivAdapter(http),
        ArcGISAdapter(http),
        AshbyAdapter(http),
        BambooHRAdapter(http),
        BreezyAdapter(http),
        CareerPages(http),
        ChEMBLAdapter(http),
        CKANAdapter(settings, http),
        DataCiteAdapter(http),
        ClinicalTrialsAdapter(http),
        CMSHospitalsAdapter(http),
        CrossrefAdapter(http),
        DBnomicsAdapter(http),
        EuropePMCAdapter(http, timeout_seconds=settings.timeout_for("europepmc")),
        FederalRegisterAdapter(http),
        FeedAdapter(settings, http),
        GBIFAdapter(http),
        GLEIFAdapter(http),
        GreenhouseAdapter(http),
        HackerNewsAdapter(http),
        LeverAdapter(http),
        NPIAdapter(http),
        OpenCharitiesAdapter(http),
        OpenFDAAdapter(settings, http),
        OpenFoodFactsAdapter(http),
        OAIAdapter(settings, http),
        OpenMeteoAdapter(http),
        OpenTopoDataAdapter(http),
        PinpointAdapter(http),
        public_filings.PublicFilingsAdapter(settings.filings_dir),
        PubChemAdapter(http),
        PubMedAdapter(http),
        SECAdapter(settings, http),
        SmartRecruitersAdapter(http),
        SocrataAdapter(settings, http),
        UniProtAdapter(http),
        USAspendingAdapter(http),
        StacAdapter(http),
        TexasTDLRAdapter(http),
        TexasComptrollerAdapter(http),
        FmcsaSaferAdapter(http),
        ConsolidatedScreeningAdapter(http),
        FemaFloodAdapter(http),
        NoaaStormEventsAdapter(http),
        WikidataAdapter(http),
        WikipediaAdapter(settings, http),
        WordPressAdapter(settings, http),
        WorkableAdapter(http),
        WorkdayAdapter(http),
        WorldBankAdapter(http, timeout_seconds=settings.timeout_for("worldbank")),
        ZenodoAdapter(http),
    ]
    adapters.extend(accounts_sources.build_adapters(http))
    adapters.extend(markets_sources.build_adapters(http))
    adapters.extend(commerce_sources.build_adapters(http))
    adapters.extend(creator_sources.build_adapters(http))
    adapters.extend(version_docs.build_adapters(http))
    adapters.append(registration_rights.EpoPatentRegister(http))
    adapters.extend(
        listed_homes.build_adapters(http, hud_timeout=settings.timeout_for("listed-homes"))
    )
    adapters.extend(stays.build_adapters(http))
    adapters.append(public_search_metrics.GovUkSearchAdapter(http))
    adapters.extend(fantasy.build_adapters(http))
    adapters.extend(
        transit_sources.build_adapters(http, swiss_timeout=settings.timeout_for("swiss-transport"))
    )
    adapters.extend(licenses_sources.build_adapters(http))
    adapters.extend(civic_sources.build_adapters(http))
    adapters.append(washington_bills.WashingtonBillsAdapter(http))
    adapters.append(us_reports.USReportsAdapter(http))
    adapters.extend(fec_committees.build_adapters(http))
    adapters.extend(census_boundaries.build_adapters(http))
    adapters.append(news_sources.PublicNewsAdapter(http))
    adapters.extend(science_sources.build_adapters(http))
    adapters.extend(audience_sources.build_adapters(http))
    adapters.extend(signals_sources.build_adapters(http))
    adapters.extend(technographics.build_adapters(http))
    adapters.extend(ip_company.build_adapters(http))
    adapters.extend(b2b_intelligence.build_adapters(settings, http))
    adapters.extend(sales_sources.build_adapters(settings, http))
    for module in (
        census_business,
        public_bodies,
        fedramp,
        cms_owners,
        sec_fulltext,
        sam_opportunities,
        email_domains,
        startup_directory,
        cms_quality,
        federal_suppliers,
        nonprofit_list,
        domain_registration,
        connecticut_registry,
        sba_loans,
        website_popularity,
        business_dynamics,
        benefit_providers,
        epa_facilities,
        job_titles,
        credit_unions,
        tax_preparers,
        uk_company_lists,
        uk_tenders,
        audit_firms,
        schools,
        state_events,
        device_makers,
        health_records,
        health_centers,
        census_languages,
        store_locations,
        wordpress_plugins,
        federal_registers,
        france_notices,
        us_addresses,
        federal_grants,
        job_tools,
        layoff_notices,
        private_deals,
        lobbying,
        company_sites,
        rental_managers,
        hotel_operators,
        employer_registers,
        industry_directories,
        fda_inspections,
        osha_enforcement,
        drug_discounts,
        osha_violations,
        food_plant_inspections,
        sec_form_adv,
        warn_notices,
        cms_hospital_affiliations,
        sec_revenue_screens,
        uscg_vessels,
        state_ucc_liens,
        asbestos_contractors,
        us_power_plants,
        city_demolition_permits,
        public_procurement_bids,
    ):
        adapters.extend(module.build_adapters(settings, http))
    adapters.extend(lakehouse.build_adapters(settings.lakehouse_dir))
    adapters.extend(entertainment_sources.build_adapters(http))
    adapters.extend(earth_sources.build_adapters(http))
    adapters.extend(finance_sources.build_adapters(http))
    adapters.extend(charters.build_adapters(http))
    adapters.extend(business_sources.build_adapters(http))
    adapters.extend(hiring_sources.build_adapters(http))
    adapters.extend(culture_sources.build_adapters(http))
    adapters.extend(knowledge_sources.build_adapters(http))
    adapters.extend(charter_operators.build_adapters(settings, http))
    adapters.extend(electric_utilities.build_adapters(settings, http))
    adapters.extend(adviser_filings.extend(build_manifest_adapters(http), settings, http))
    adapters.extend(
        PortalAdapter(
            http,
            pub,
            timeout_seconds=settings.timeout_for(pub.id),
            socrata_app_token=settings.socrata_app_token,
        )
        for pub in publishers()
    )
    return adapters
