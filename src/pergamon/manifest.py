from __future__ import annotations

import json
import os
import re
from collections import Counter
from importlib import resources
from typing import Any, Literal, cast
from urllib.parse import quote

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    create_model,
    model_validator,
)

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    InvalidOptions,
    PrimitiveMappingError,
    ProviderNotConfigured,
    UpstreamError,
)
from pergamon.http import HttpGateway, ensure_allowed_url, ensure_success
from pergamon.primitive_utils import as_dict, as_list, int_value, stable_id, string_value
from pergamon.primitives import PRIMITIVE_ADAPTER, Primitive, PrimitiveKind
from pergamon.providers.base import SourceAdapter

_OPTION_PATTERN = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


class ManifestAuth(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    env: str = Field(pattern=r"^PERGAMON_[A-Z0-9_]+$")
    location: Literal["query", "header"] = Field(default="query", alias="in")
    name: str = Field(min_length=1, max_length=120)
    prefix: str = Field(default="", max_length=40)
    required: bool = False


class ManifestRequest(BaseModel):
    method: Literal["GET", "POST"] = "GET"
    path: str = ""
    query: dict[str, JsonValue] = Field(default_factory=dict)
    body: JsonValue | None = None
    headers: dict[str, str] = Field(default_factory=dict)


class NumberedPages(BaseModel, extra="forbid"):
    current: str = Field(min_length=1)
    count: str = Field(min_length=1)


class ManifestResponse(BaseModel):
    data: JsonValue = Field(default_factory=lambda: cast(JsonValue, {"$path": "$"}))
    total_path: str | None = None
    next_path: str | NumberedPages | None = None
    empty_object: bool = Field(
        default=False, description="The publisher sends {} when nothing matches."
    )


class ManifestPrimitive(BaseModel):
    kind: PrimitiveKind
    items_path: str = "$"
    id: JsonValue | None = None
    title: JsonValue | None = None
    distinguish_by: str | None = None
    fields: dict[str, JsonValue] = Field(default_factory=dict)


class ManifestCapability(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]*$")
    summary: str = Field(min_length=1, max_length=300)
    input: dict[str, JsonValue] = Field(default_factory=dict)
    request: ManifestRequest
    response: ManifestResponse = Field(default_factory=ManifestResponse)
    primitive: ManifestPrimitive | None = None
    cache_ttl_seconds: int | None = Field(default=None, ge=0, le=604_800)
    timeout_seconds: float | None = Field(default=None, gt=0, le=120)


class ManifestExample(BaseModel):
    model_config = ConfigDict(extra="forbid")

    capability: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]*$")
    options: dict[str, JsonValue]


class ManifestPublication(BaseModel):
    """Build-time metadata that places a reviewed keyless manifest in the explorer.

    It names an existing task card and gives one example per capability. The build derives the
    live-verification cases, the explorer category and the task listing from it.
    """

    model_config = ConfigDict(extra="forbid")

    task: str = Field(pattern=r"^[a-z0-9-]+$")
    examples: tuple[ManifestExample, ...] = Field(min_length=1)


class ProviderManifest(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str
    description: str
    homepage: str
    license: str | None = None
    attribution: str | None = None
    base_url: str
    allowed_hosts: tuple[str, ...] = Field(min_length=1)
    auth: ManifestAuth | None = None
    cache_ttl_seconds: int | None = Field(default=None, ge=0, le=604_800)
    timeout_seconds: float | None = Field(default=None, gt=0, le=120)
    capabilities: tuple[ManifestCapability, ...] = Field(min_length=1)
    publication: ManifestPublication | None = None

    @model_validator(mode="after")
    def _publication_matches_capabilities(self) -> ProviderManifest:
        publication = self.publication
        if publication is None:
            return self
        if self.auth is not None:
            raise ValueError("publication is for keyless providers; this manifest declares auth")
        capabilities = {capability.id: capability for capability in self.capabilities}
        if len(capabilities) != len(self.capabilities):
            raise ValueError("capability ids must be unique to publish a manifest")
        seen: set[str] = set()
        for example in publication.examples:
            capability = capabilities.get(example.capability)
            if capability is None:
                raise ValueError(f"example for unknown capability {example.capability!r}")
            if example.capability in seen:
                raise ValueError(f"more than one example for {example.capability!r}")
            seen.add(example.capability)
            model = model_from_schema(f"{self.id}_{example.capability}", capability.input)
            try:
                model.model_validate(example.options)
            except ValidationError as exc:
                problems = "; ".join(
                    f"{'.'.join(str(part) for part in error['loc']) or 'options'}: {error['msg']}"
                    for error in exc.errors(include_url=False)
                )
                raise ValueError(f"invalid example for {example.capability!r}: {problems}") from exc
        missing = sorted(set(capabilities) - seen)
        if missing:
            raise ValueError(f"no example for capabilities {missing}")
        return self


def _annotation_for(schema: dict[str, JsonValue]) -> object:
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return Literal[tuple(enum)]
    schema_type = schema.get("type")
    if schema_type == "string":
        return str
    if schema_type == "integer":
        return int
    if schema_type == "number":
        return float
    if schema_type == "boolean":
        return bool
    if schema_type == "array":
        items = as_dict(schema.get("items")) or {}
        return list.__class_getitem__(_annotation_for(items))
    if schema_type == "object":
        return dict[str, JsonValue]
    return JsonValue


def _field_constraints(schema: dict[str, JsonValue]) -> dict[str, Any]:
    constraints: dict[str, Any] = {}
    mapping = {
        "minLength": "min_length",
        "maxLength": "max_length",
        "pattern": "pattern",
        "minimum": "ge",
        "maximum": "le",
        "exclusiveMinimum": "gt",
        "exclusiveMaximum": "lt",
        "minItems": "min_length",
        "maxItems": "max_length",
    }
    for source, target in mapping.items():
        value = schema.get(source)
        if isinstance(value, (str, int, float)):
            constraints[target] = value
    return constraints


def model_from_schema(name: str, schema: dict[str, JsonValue]) -> type[BaseModel]:
    if schema.get("type", "object") != "object":
        raise ValueError(f"Manifest input schema for {name} must be an object")
    properties = as_dict(schema.get("properties")) or {}
    required_values = as_list(schema.get("required")) or []
    required = {value for value in required_values if isinstance(value, str)}
    fields: dict[str, tuple[type[Any], Any]] = {}
    for property_name, raw_schema in properties.items():
        property_schema = as_dict(raw_schema) or {}
        annotation = _annotation_for(property_schema)
        constraints = _field_constraints(property_schema)
        description = string_value(property_schema.get("description"))
        if description:
            constraints["description"] = description
        if property_name in required:
            default: object = ...
        else:
            default = property_schema.get("default")
            if default is None:
                annotation = annotation | None  # type: ignore[operator]
        fields[property_name] = (
            cast(type[Any], annotation),
            Field(default, **constraints),
        )
    return cast(
        type[BaseModel],
        create_model(
            name,
            __config__=ConfigDict(extra="forbid"),
            **fields,  # type: ignore[call-overload]
        ),
    )


def _resolve_option_template(template: JsonValue, options: dict[str, JsonValue]) -> JsonValue:
    if isinstance(template, str):
        exact = _OPTION_PATTERN.fullmatch(template)
        if exact:
            return options.get(exact.group(1))

        def replace(match: re.Match[str]) -> str:
            value = options.get(match.group(1))
            return "" if value is None else str(value)

        return _OPTION_PATTERN.sub(replace, template)
    if isinstance(template, list):
        return [_resolve_option_template(item, options) for item in template]
    if isinstance(template, dict):
        return {key: _resolve_option_template(value, options) for key, value in template.items()}
    return template


def _resolve_path(value: JsonValue | None, path: str) -> JsonValue | None:
    if path in ("", "$"):
        return value
    current: JsonValue | None = value
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            current = current[index] if 0 <= index < len(current) else None
        else:
            return None
    return current


def _has_path(value: JsonValue, path: str) -> bool:
    """True when the payload names this path, also when its value is null."""
    parent, _, last = path.rpartition(".")
    holder = _resolve_path(value, parent)
    if isinstance(holder, dict):
        return last in holder
    return isinstance(holder, list) and last.isdigit()


def _template_paths(template: JsonValue) -> set[str]:
    """Every field of the reply that a response template reads."""
    if isinstance(template, dict):
        path = template.get("$path")
        if set(template) == {"$path"} and isinstance(path, str):
            return {path}
        return set().union(*(_template_paths(value) for value in template.values()))
    if isinstance(template, list):
        return set().union(*(_template_paths(value) for value in template))
    return set()


def _resolve_response_template(
    template: JsonValue,
    payload: JsonValue,
    *,
    context: str,
) -> JsonValue:
    if isinstance(template, str):
        return template
    if isinstance(template, list):
        return [_resolve_response_template(item, payload, context=context) for item in template]
    if not isinstance(template, dict):
        return template
    if set(template) == {"$path"}:
        path = template["$path"]
        if not isinstance(path, str):
            raise PrimitiveMappingError(f"{context}: $path must be a string")
        return _resolve_path(payload, path)
    if set(template) == {"$length"}:
        value = _resolve_response_template(template["$length"], payload, context=context)
        if isinstance(value, (list, dict, str)):
            return len(value)
        raise PrimitiveMappingError(f"{context}: $length target is not sized")
    if set(template) == {"$concat"}:
        parts = as_list(template["$concat"])
        if parts is None:
            raise PrimitiveMappingError(f"{context}: $concat requires an array")
        return "".join(
            item
            for item in (
                string_value(
                    _resolve_response_template(part, payload, context=context)
                )
                for part in parts
            )
            if item
        )
    if set(template) == {"$list"}:
        value = _resolve_response_template(template["$list"], payload, context=context)
        return [value] if value is not None else []
    if set(template) == {"$join"}:
        spec = as_dict(template["$join"]) or {}
        value = _resolve_response_template(spec.get("value"), payload, context=context)
        separator = string_value(spec.get("separator")) or ","
        if isinstance(value, list):
            return separator.join(item for item in (string_value(entry) for entry in value) if item)
        return ""
    if set(template) == {"$map"}:
        spec = as_dict(template["$map"]) or {}
        items_value = _resolve_response_template(spec.get("items"), payload, context=context)
        if items_value is None and spec.get("optional") is True:
            return None
        items = as_list(items_value)
        if items is None:
            raise PrimitiveMappingError(f"{context}: $map items is not an array")
        field = string_value(spec.get("field"))
        if not field:
            raise PrimitiveMappingError(f"{context}: $map field is required")
        result: list[JsonValue] = []
        for item in items:
            item_dict = as_dict(item)
            if item_dict is None:
                continue
            result.append(_resolve_path(item_dict, field))
        return result
    return {
        key: _resolve_response_template(value, payload, context=context)
        for key, value in template.items()
    }


def _primitive_from_item(
    provider: str,
    spec: ManifestPrimitive,
    item: JsonValue,
    *,
    index: int,
) -> Primitive:
    record = as_dict(item)
    if record is None:
        raise PrimitiveMappingError(
            f"{provider}: primitive item {index} is not an object",
            details={"index": index},
        )
    resolved_id = (
        _resolve_response_template(spec.id, item, context=f"{provider} primitive id")
        if spec.id is not None
        else None
    )
    resolved_title = (
        _resolve_response_template(spec.title, item, context=f"{provider} primitive title")
        if spec.title is not None
        else None
    )
    fields: dict[str, JsonValue] = {}
    for key, template in spec.fields.items():
        value = _resolve_response_template(
            template,
            item,
            context=f"{provider} primitive field {key}",
        )
        if value is not None:
            fields[key] = value
    title = (
        string_value(resolved_title)
        or string_value(fields.get("name"))
        or string_value(resolved_id)
    )
    if not title:
        raise PrimitiveMappingError(
            f"{provider}: primitive item {index} has no title",
            details={"index": index},
        )
    primitive_id_value = string_value(resolved_id) or f"{provider}:{title}"
    payload: dict[str, JsonValue] = {
        "id": primitive_id_value,
        "provider": provider,
        "kind": spec.kind,
        "title": title,
        **fields,
    }
    try:
        return PRIMITIVE_ADAPTER.validate_python(payload)
    except ValidationError as exc:
        errors: list[JsonValue] = [
            {
                "location": list(error["loc"]),
                "message": error["msg"],
                "type": error["type"],
            }
            for error in exc.errors(include_url=False)
        ]
        raise PrimitiveMappingError(
            f"{provider}: primitive validation failed for item {index}",
            details={"index": index, "errors": errors},
        ) from exc


class DeclarativeAdapter(SourceAdapter):
    def __init__(self, manifest: ProviderManifest, http: HttpGateway) -> None:
        self._manifest = manifest
        self._http = http
        self.provider_id = manifest.id
        self._input_models = {
            capability.id: model_from_schema(
                f"{manifest.id}_{capability.id.replace('.', '_').replace('-', '_')}",
                capability.input,
            )
            for capability in manifest.capabilities
        }
        super().__init__()

    @property
    def manifest(self) -> ProviderManifest:
        return self._manifest

    def primitive_capabilities(self) -> set[str]:
        return {
            capability.id
            for capability in self._manifest.capabilities
            if capability.primitive is not None
        }

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self._manifest.id,
            name=self._manifest.name,
            description=self._manifest.description,
            homepage=self._manifest.homepage,
            license=self._manifest.license,
            attribution=self._manifest.attribution,
            capabilities=tuple(
                CapabilityDescriptor(
                    id=capability.id,
                    summary=capability.summary,
                    input_model=self._input_models[capability.id],
                )
                for capability in self._manifest.capabilities
            ),
        )

    async def execute(
        self,
        capability_id: str,
        options: BaseModel,
        *,
        request_id: str,
    ) -> AdapterResult:
        capability = next(
            (item for item in self._manifest.capabilities if item.id == capability_id),
            None,
        )
        if capability is None:
            raise InvalidOptions(f"Unknown capability: {capability_id}")
        option_values = options.model_dump(mode="json")
        path = self._render_path(capability.request.path, option_values)
        url = self._manifest.base_url.rstrip("/") + path
        ensure_allowed_url(url, self._manifest.allowed_hosts)
        query = self._render_query(capability.request.query, option_values)
        headers = dict(capability.request.headers)
        self._apply_auth(query, headers)
        body = (
            _resolve_option_template(capability.request.body, option_values)
            if capability.request.body is not None
            else None
        )
        timeout_seconds = capability.timeout_seconds or self._manifest.timeout_seconds
        if capability.request.method == "POST":
            result = await self._http.post_json(
                url,
                allowed_hosts=self._manifest.allowed_hosts,
                params=query,
                headers=headers,
                json_body=body,
                timeout_seconds=timeout_seconds,
            )
        else:
            result = await self._http.get(
                url,
                allowed_hosts=self._manifest.allowed_hosts,
                params=query,
                headers=headers,
                timeout_seconds=timeout_seconds,
            )
        ensure_success(result, provider=self.provider_id)
        payload = result.json()
        if payload == {} and capability.response.empty_object and capability.primitive:
            payload = {capability.primitive.items_path: []}
        self._check_shape(capability, payload)
        data = _resolve_response_template(
            capability.response.data,
            payload,
            context=f"{self.provider_id}/{capability_id}",
        )
        total = (
            int_value(_resolve_path(payload, capability.response.total_path))
            if capability.response.total_path
            else None
        )
        paging = capability.response.next_path
        next_cursor = None
        if isinstance(paging, NumberedPages):
            current = _resolve_path(payload, paging.current)
            count = _resolve_path(payload, paging.count)
            if type(current) is not int or type(count) is not int or current < 1 or count < 0:
                raise PrimitiveMappingError(f"{self.provider_id}: invalid page number or count")
            if current < count:
                next_cursor = str(current + 1)
        elif paging:
            next_cursor = string_value(_resolve_path(payload, paging))
        primitives: list[Primitive] = []
        if capability.primitive is not None:
            items_value = _resolve_path(payload, capability.primitive.items_path)
            if isinstance(items_value, list):
                items = items_value
            elif items_value is None:
                items = []
            else:
                items = [items_value]
            primitives = [
                _primitive_from_item(
                    self.provider_id,
                    capability.primitive,
                    item,
                    index=index,
                )
                for index, item in enumerate(items)
            ]
            if discriminator := capability.primitive.distinguish_by:
                frequencies = Counter(p.id for p in primitives)
                for primitive, raw in zip(primitives, items, strict=True):
                    if frequencies[primitive.id] > 1:
                        value = _resolve_path(raw, discriminator)
                        if value is None:
                            raise PrimitiveMappingError("Missing field for repeated record ID")
                        primitive.id = stable_id(self.provider_id, [primitive.id, value])
        auth = self._manifest.auth
        private_param = auth.name if auth and auth.location == "query" else None
        return AdapterResult(
            data=data,
            source_urls=[result.source_url(private_param)],
            upstream_status=result.status_code,
            page=Page(next_cursor=next_cursor, total=total),
            primitives=primitives,
            cache_ttl_seconds=(
                capability.cache_ttl_seconds
                if capability.cache_ttl_seconds is not None
                else self._manifest.cache_ttl_seconds
            ),
            license=self._manifest.license,
            attribution=self._manifest.attribution,
        )

    def _check_shape(self, capability: ManifestCapability, payload: JsonValue) -> None:
        """Tell an empty result from a reply of another shape, such as a notice that the API moved.

        A reply that names none of the fields this source always sends is not an answer. Neither is
        a count of matches or a next page without the list. A page past the end sends its empty
        list along.
        """
        paths = _template_paths(capability.response.data)
        paths.add(capability.response.total_path or "$")
        paging = capability.response.next_path
        paths |= {paging.current, paging.count} if isinstance(paging, NumberedPages) else set()
        listed = True
        if capability.primitive is not None:
            paths.add(capability.primitive.items_path)
            listed = _resolve_path(payload, capability.primitive.items_path) is not None
        total = capability.response.total_path
        more = bool(total and int_value(_resolve_path(payload, total))) or (
            isinstance(paging, str) and bool(_resolve_path(payload, paging))
        )
        named = paths - {"", "$"}
        if (more and not listed) or (
            named and not any(_has_path(payload, path) for path in named)
        ):
            raise UpstreamError(
                f"{self.provider_id} sent a reply without the fields this source reads. The "
                "publisher may have changed its format, so this is not an empty result.",
            )

    def _render_path(self, path_template: str, options: dict[str, JsonValue]) -> str:
        def replace(match: re.Match[str]) -> str:
            value = options.get(match.group(1))
            if value is None:
                raise InvalidOptions(f"Missing path option: {match.group(1)}")
            return quote(str(value), safe="")

        return _OPTION_PATTERN.sub(replace, path_template)

    def _render_query(
        self,
        query: dict[str, JsonValue],
        options: dict[str, JsonValue],
    ) -> dict[str, str | int | float | bool | None]:
        rendered: dict[str, str | int | float | bool | None] = {}
        for key, template in query.items():
            value = _resolve_option_template(template, options)
            if value is None:
                continue
            if isinstance(value, (str, int, float, bool)):
                rendered[key] = value
            elif isinstance(value, list):
                rendered[key] = ",".join(
                    item for item in (string_value(entry) for entry in value) if item
                )
            else:
                rendered[key] = json.dumps(value, separators=(",", ":"))
        return rendered

    def check_configuration(self) -> None:
        auth = self._manifest.auth
        if auth and auth.required and not os.environ.get(auth.env):
            raise ProviderNotConfigured(
                f"{self.provider_id} requires {auth.env} to be configured"
            )

    def _apply_auth(
        self,
        query: dict[str, str | int | float | bool | None],
        headers: dict[str, str],
    ) -> None:
        auth = self._manifest.auth
        if auth is None:
            return
        self.check_configuration()
        value = os.environ.get(auth.env)
        if not value:
            return
        credential = f"{auth.prefix}{value}"
        if auth.location == "query":
            query[auth.name] = credential
        else:
            headers[auth.name] = credential


def load_manifests() -> list[ProviderManifest]:
    manifest_dir = resources.files("pergamon.manifests")
    manifests: list[ProviderManifest] = []
    for entry in sorted(manifest_dir.iterdir(), key=lambda item: item.name):
        if entry.name.startswith("_") or not entry.name.endswith(".json"):
            continue
        payload = json.loads(entry.read_text(encoding="utf-8"))
        manifest = ProviderManifest.model_validate(payload)
        ensure_allowed_url(manifest.base_url, manifest.allowed_hosts)
        manifests.append(manifest)
    return manifests


def build_manifest_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [DeclarativeAdapter(manifest, http) for manifest in load_manifests()]
