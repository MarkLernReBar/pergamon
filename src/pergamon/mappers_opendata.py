from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta

from pydantic import JsonValue

from pergamon.errors import PrimitiveMappingError
from pergamon.primitive_utils import (
    PrimitiveMapperRegistry,
    as_dict,
    as_list,
    parse_datetime,
    primitive_id,
    string_value,
)
from pergamon.primitives import (
    Dataset,
    Distribution,
    Entity,
    Observation,
    Place,
    Primitive,
    Product,
    Taxon,
)


def _require_dict(value: JsonValue | None, context: str) -> dict[str, JsonValue]:
    result = as_dict(value)
    if result is None:
        raise PrimitiveMappingError(f"Expected object for {context}")
    return result


def _require_list(value: JsonValue | None, context: str) -> list[JsonValue]:
    result = as_list(value)
    if result is None:
        raise PrimitiveMappingError(f"Expected array for {context}")
    return result


def socrata_records(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Socrata data")
    records = _require_list(payload.get("records"), "Socrata records")
    primitives: list[Primitive] = []
    for item in records:
        record = _require_dict(item, "Socrata record")
        record_id = string_value(record.get(":id")) or string_value(record.get("id"))
        title = next(
            (
                string_value(value)
                for value in record.values()
                if string_value(value) and not isinstance(value, (dict, list))
            ),
            None,
        )
        primitives.append(
            Entity(
                id=primitive_id(provider, record_id or title),
                provider=provider,
                title=title or record_id or "Socrata record",
                name=title or record_id or "Socrata record",
                entity_type="socrata_record",
                identifiers={"socrata_id": record_id} if record_id else {},
                attributes=dict(record),
            )
        )
    return primitives


def socrata_datasets(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Socrata catalog")
    datasets = _require_list(payload.get("datasets"), "Socrata datasets")
    primitives: list[Primitive] = []
    for item in datasets:
        dataset = _require_dict(item, "Socrata dataset")
        resource = as_dict(dataset.get("resource")) or {}
        name = string_value(resource.get("name")) or string_value(dataset.get("name")) or "Dataset"
        dataset_id = string_value(resource.get("id")) or string_value(dataset.get("id"))
        link = string_value(dataset.get("link")) or string_value(resource.get("link"))
        primitives.append(
            Dataset(
                id=primitive_id(provider, dataset_id or name),
                provider=provider,
                title=name,
                name=name,
                description=string_value(resource.get("description")),
                url=link,
                identifiers={"socrata_dataset": dataset_id} if dataset_id else {},
                publisher=string_value(resource.get("attribution")),
                attributes=dict(dataset),
            )
        )
    return primitives


def _ckan_dataset(provider: str, record: dict[str, JsonValue]) -> Dataset:
    name = string_value(record.get("title")) or string_value(record.get("name")) or "Dataset"
    dataset_id = string_value(record.get("id")) or string_value(record.get("name"))
    organization = as_dict(record.get("organization")) or {}
    resources = as_list(record.get("resources")) or []
    distributions: list[Distribution] = []
    for resource_value in resources:
        resource = as_dict(resource_value)
        if resource is None:
            continue
        url = string_value(resource.get("url"))
        if url:
            distributions.append(
                Distribution(
                    url=url,
                    format=string_value(resource.get("format")),
                    title=string_value(resource.get("name")),
                )
            )
    return Dataset(
        id=primitive_id(provider, dataset_id or name),
        provider=provider,
        title=name,
        name=name,
        description=string_value(record.get("notes")),
        url=string_value(record.get("url")),
        identifiers={"ckan_package": dataset_id} if dataset_id else {},
        publisher=string_value(organization.get("title")),
        distributions=distributions,
        attributes=dict(record),
    )


def ckan_packages(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "CKAN data")
    if capability == "packages.get":
        return [_ckan_dataset(provider, _require_dict(payload.get("package"), "CKAN package"))]
    packages = _require_list(payload.get("packages"), "CKAN packages")
    return [_ckan_dataset(provider, _require_dict(item, "CKAN package")) for item in packages]


def ckan_records(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "CKAN DataStore data")
    records = _require_list(payload.get("records"), "CKAN DataStore records")
    primitives: list[Primitive] = []
    for item in records:
        record = _require_dict(item, "CKAN DataStore record")
        record_id = string_value(record.get("_id")) or string_value(record.get("id"))
        title = next(
            (
                string_value(value)
                for value in record.values()
                if string_value(value) and not isinstance(value, (dict, list))
            ),
            None,
        )
        primitives.append(
            Entity(
                id=primitive_id(provider, record_id or title),
                provider=provider,
                title=title or record_id or "CKAN record",
                name=title or record_id or "CKAN record",
                entity_type="ckan_datastore_record",
                identifiers={"ckan_record": record_id} if record_id else {},
                attributes=dict(record),
            )
        )
    return primitives


def _product(provider: str, record: dict[str, JsonValue]) -> Product:
    code = string_value(record.get("code"))
    name = string_value(record.get("product_name")) or code or "Product"
    return Product(
        id=primitive_id(provider, code or name),
        provider=provider,
        title=name,
        name=name,
        brand=string_value(record.get("brands")),
        description=string_value(record.get("generic_name")),
        url=f"https://world.openfoodfacts.org/product/{code}" if code else None,
        identifiers={"barcode": code} if code else {},
        attributes=dict(record),
    )


def openfoodfacts_products(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Open Food Facts data")
    if capability == "products.get":
        return [_product(provider, _require_dict(payload.get("product"), "product"))]
    products = _require_list(payload.get("products"), "products")
    return [_product(provider, _require_dict(item, "product")) for item in products]


def _taxon(provider: str, record: dict[str, JsonValue]) -> Taxon:
    key = string_value(record.get("key"))
    scientific_name = (
        string_value(record.get("scientificName"))
        or string_value(record.get("canonicalName"))
        or "Taxon"
    )
    return Taxon(
        id=primitive_id(provider, key or scientific_name),
        provider=provider,
        title=scientific_name,
        scientific_name=scientific_name,
        rank=string_value(record.get("rank")),
        kingdom=string_value(record.get("kingdom")),
        family=string_value(record.get("family")),
        identifiers={"gbif_taxon": key} if key else {},
        attributes=dict(record),
    )


def gbif_species(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "GBIF species data")
    if capability == "species.get":
        return [_taxon(provider, _require_dict(payload.get("species"), "GBIF species"))]
    results = _require_list(payload.get("results"), "GBIF species results")
    return [_taxon(provider, _require_dict(item, "GBIF species")) for item in results]


def _occurrence(provider: str, record: dict[str, JsonValue]) -> Observation:
    key = string_value(record.get("key"))
    species = string_value(record.get("species")) or string_value(record.get("scientificName"))
    country = string_value(record.get("country"))
    event_date = record.get("eventDate") or record.get("year")
    return Observation(
        id=primitive_id(provider, key or species),
        provider=provider,
        title=f"Occurrence: {species or key or 'unknown'}",
        metric="gbif_occurrence",
        value=1,
        observed_at=parse_datetime(event_date),
        dimensions={
            "species": species,
            "country": country,
            "basis_of_record": string_value(record.get("basisOfRecord")),
        },
        identifiers={"gbif_occurrence": key} if key else {},
        attributes=dict(record),
    )


def gbif_occurrences(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "GBIF occurrence data")
    if capability == "occurrences.get":
        return [_occurrence(provider, _require_dict(payload.get("occurrence"), "GBIF occurrence"))]
    results = _require_list(payload.get("results"), "GBIF occurrences")
    return [_occurrence(provider, _require_dict(item, "GBIF occurrence")) for item in results]


def _daily_forecast(
    provider: str, forecast: dict[str, JsonValue], requested: list[JsonValue]
) -> list[Primitive]:
    daily = _require_dict(forecast.get("daily"), "Open-Meteo daily forecast")
    units = _require_dict(forecast.get("daily_units"), "Open-Meteo daily units")
    zone = string_value(forecast.get("timezone"))
    times = _require_list(daily.get("time"), "Open-Meteo daily dates")
    if not zone or not times or len(times) > 16:
        raise PrimitiveMappingError("Missing time zone or invalid number of daily dates")
    columns = {}
    for key in requested:
        if not isinstance(key, str) or key == "time" or not isinstance(units.get(key), str):
            raise PrimitiveMappingError("Missing a requested daily unit")
        values = _require_list(daily.get(key), f"Open-Meteo {key}")
        if len(values) != len(times):
            raise PrimitiveMappingError("Daily values and dates have different lengths")
        columns[key] = values
    lat, lon = forecast.get("latitude"), forecast.get("longitude")
    rows: list[Primitive] = []
    previous = None
    for index, stamp in enumerate(times):
        try:
            day = date.fromisoformat(str(stamp))
        except ValueError as exc:
            raise PrimitiveMappingError("Invalid daily forecast date") from exc
        if previous is not None and day != previous + timedelta(days=1):
            raise PrimitiveMappingError("Daily forecast dates must be consecutive")
        previous = day
        rows.append(
            Observation(
                id=primitive_id(provider, "daily", lat, lon, stamp),
                provider=provider,
                title=f"Daily forecast for {lat}, {lon} on {stamp}",
                metric="weather_forecast_daily",
                value={"time": stamp, **{k: v[index] for k, v in columns.items()}},
                dimensions={"latitude": lat, "longitude": lon, "timezone": zone, "units": units},
            )
        )
    return rows


def openmeteo_forecast(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Open-Meteo data")
    forecast = _require_dict(payload.get("forecast"), "Open-Meteo forecast")
    daily = as_list(options.get("daily"))
    if daily and options.get("current") == []:
        return _daily_forecast(provider, forecast, daily)
    current = as_dict(forecast.get("current")) or {}
    units = as_dict(forecast.get("current_units")) or {}
    measurements = current.keys() - {"time", "interval"}
    unit = string_value(units.get(next(iter(measurements)))) if len(measurements) == 1 else None
    latitude = forecast.get("latitude")
    longitude = forecast.get("longitude")
    timezone = string_value(forecast.get("timezone"))
    return [
        Observation(
            id=primitive_id(provider, latitude, longitude, current.get("time")),
            provider=provider,
            title=f"Weather forecast for {latitude}, {longitude}",
            metric="weather_forecast",
            value=current,
            unit=unit,
            observed_at=parse_datetime(current.get("time")),
            dimensions={
                "latitude": latitude,
                "longitude": longitude,
                "timezone": timezone,
                "units": units,
            },
            attributes=dict(forecast),
        )
    ]


def openmeteo_places(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Open-Meteo geocoding")
    places = _require_list(payload.get("places"), "Open-Meteo places")
    primitives: list[Primitive] = []
    for item in places:
        place = _require_dict(item, "Open-Meteo place")
        name = string_value(place.get("name")) or "Place"
        place_id = string_value(place.get("id"))
        latitude = place.get("latitude")
        longitude = place.get("longitude")
        primitives.append(
            Place(
                id=primitive_id(provider, place_id or name),
                provider=provider,
                title=name,
                name=name,
                latitude=float(latitude) if isinstance(latitude, (int, float)) else None,
                longitude=float(longitude) if isinstance(longitude, (int, float)) else None,
                address=", ".join(
                    part
                    for part in (
                        string_value(place.get("admin1")),
                        string_value(place.get("country")),
                    )
                    if part
                )
                or None,
                place_type=string_value(place.get("feature_code")),
                url=f"https://www.geonames.org/{place_id}/" if place_id and place_id.isdigit()
                else None,
                identifiers={"geonames": place_id} if place_id else {},
                attributes=dict(place),
            )
        )
    return primitives


def opentopodata_elevations(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Open Topo Data")
    elevation = _require_dict(payload.get("elevation"), "Open Topo Data response")
    results = _require_list(elevation.get("results"), "Open Topo Data results")
    primitives: list[Primitive] = []
    for item in results:
        result = _require_dict(item, "Open Topo Data result")
        location = as_dict(result.get("location")) or {}
        lat = location.get("lat")
        lon = location.get("lng")
        value = result.get("elevation")
        primitives.append(
            Observation(
                id=primitive_id(provider, lat, lon, result.get("dataset")),
                provider=provider,
                title=f"Elevation at {lat}, {lon}",
                metric="elevation",
                value=value,
                unit="m",
                dimensions={
                    "latitude": lat,
                    "longitude": lon,
                    "dataset": string_value(result.get("dataset")),
                },
                attributes=dict(result),
            )
        )
    return primitives


def register(registry: PrimitiveMapperRegistry) -> None:
    registry.register("socrata", "records.query", socrata_records)
    registry.register("socrata", "datasets.search", socrata_datasets)
    registry.register("ckan", "packages.search", ckan_packages)
    registry.register("ckan", "packages.get", ckan_packages)
    registry.register("ckan", "datastore.search", ckan_records)
    registry.register("openfoodfacts", "products.get", openfoodfacts_products)
    registry.register("openfoodfacts", "products.search", openfoodfacts_products)
    registry.register("gbif", "species.search", gbif_species)
    registry.register("gbif", "species.get", gbif_species)
    registry.register("gbif", "occurrences.search", gbif_occurrences)
    registry.register("gbif", "occurrences.get", gbif_occurrences)
    registry.register("openmeteo", "forecast.get", openmeteo_forecast)
    registry.register("openmeteo", "geocoding.search", openmeteo_places)
    registry.register("opentopodata", "elevation.get", opentopodata_elevations)
