from __future__ import annotations

from datetime import datetime
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import BaseModel, Field, JsonValue, TypeAdapter

PrimitiveKind = Literal[
    "publication",
    "organization",
    "person",
    "job_posting",
    "product",
    "event",
    "place",
    "dataset",
    "filing",
    "award",
    "observation",
    "study",
    "compound",
    "taxon",
    "discussion",
    "document",
    "entity",
]


class Link(BaseModel):
    url: str
    rel: str | None = None
    media_type: str | None = None


class Offer(BaseModel):
    price: float | None = Field(default=None, ge=0)
    currency: str | None = None
    availability: str | None = None
    url: str | None = None


class Distribution(BaseModel):
    url: str
    format: str | None = None
    media_type: str | None = None
    title: str | None = None


class Compensation(BaseModel):
    minimum: float | None = Field(default=None, ge=0)
    maximum: float | None = Field(default=None, ge=0)
    currency: str | None = None
    interval: str | None = None


class PrimitiveBase(BaseModel):
    id: str
    kind: PrimitiveKind
    provider: str
    title: str
    summary: str | None = None
    url: str | None = None
    identifiers: dict[str, str] = Field(default_factory=dict)
    labels: list[str] = Field(default_factory=list)
    published_at: datetime | None = None
    updated_at: datetime | None = None
    attributes: dict[str, JsonValue] = Field(default_factory=dict)


class Publication(PrimitiveBase):
    kind: Literal["publication"] = "publication"
    authors: list[str] = Field(default_factory=list)
    abstract: str | None = None
    venue: str | None = None
    doi: str | None = None


class Organization(PrimitiveBase):
    kind: Literal["organization"] = "organization"
    name: str
    legal_name: str | None = None
    headquarters: str | None = None
    jurisdiction: str | None = None
    description: str | None = None
    website: str | None = None
    industry: str | None = None
    location: str | None = None


class Person(PrimitiveBase):
    kind: Literal["person"] = "person"
    name: str
    given_name: str | None = None
    family_name: str | None = None
    roles: list[str] = Field(default_factory=list)
    affiliations: list[str] = Field(default_factory=list)


class JobPosting(PrimitiveBase):
    kind: Literal["job_posting"] = "job_posting"
    organization: str | None = None
    locations: list[str] = Field(default_factory=list)
    employment_type: str | None = None
    workplace_type: str | None = None
    compensation: Compensation | None = None
    posted_at: datetime | None = None
    valid_through: datetime | None = None
    description: str | None = None


class Product(PrimitiveBase):
    kind: Literal["product"] = "product"
    name: str
    brand: str | None = None
    description: str | None = None
    offers: list[Offer] = Field(default_factory=list)
    rating: float | None = Field(default=None, ge=0, le=5)


class Event(PrimitiveBase):
    kind: Literal["event"] = "event"
    name: str
    start_at: datetime | None = None
    end_at: datetime | None = None
    location: str | None = None
    organizer: str | None = None


class Place(PrimitiveBase):
    kind: Literal["place"] = "place"
    name: str
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    address: str | None = None
    place_type: str | None = None


class Dataset(PrimitiveBase):
    kind: Literal["dataset"] = "dataset"
    name: str
    description: str | None = None
    publisher: str | None = None
    distributions: list[Distribution] = Field(default_factory=list)


class Filing(PrimitiveBase):
    kind: Literal["filing"] = "filing"
    entity_name: str
    form_type: str | None = None
    filed_at: datetime | None = None
    period_end: datetime | None = None
    accession_number: str | None = None
    documents: list[Link] = Field(default_factory=list)


class Award(PrimitiveBase):
    kind: Literal["award"] = "award"
    recipient_name: str
    recipient_location: str | None = None
    amount: float | None = None
    currency: str | None = None
    awarding_agency: str | None = None
    start_date: datetime | None = None
    end_date: datetime | None = None


class Observation(PrimitiveBase):
    kind: Literal["observation"] = "observation"
    metric: str
    value: JsonValue
    unit: str | None = None
    observed_at: datetime | None = None
    dimensions: dict[str, JsonValue] = Field(default_factory=dict)


class Study(PrimitiveBase):
    kind: Literal["study"] = "study"
    status: str | None = None
    phase: str | None = None
    conditions: list[str] = Field(default_factory=list)
    interventions: list[str] = Field(default_factory=list)
    sponsor: str | None = None
    start_date: datetime | None = None


class Compound(PrimitiveBase):
    kind: Literal["compound"] = "compound"
    name: str
    formula: str | None = None
    molecular_weight: float | None = Field(default=None, ge=0)
    smiles: str | None = None


class Taxon(PrimitiveBase):
    kind: Literal["taxon"] = "taxon"
    scientific_name: str
    rank: str | None = None
    kingdom: str | None = None
    family: str | None = None


class Discussion(PrimitiveBase):
    kind: Literal["discussion"] = "discussion"
    author: str | None = None
    score: int | None = None
    comment_count: int | None = Field(default=None, ge=0)


class Document(PrimitiveBase):
    kind: Literal["document"] = "document"
    document_type: str | None = None
    authors: list[str] = Field(default_factory=list)
    content: str | None = None


class Entity(PrimitiveBase):
    kind: Literal["entity"] = "entity"
    entity_type: str
    name: str


Primitive = Annotated[
    Publication
    | Organization
    | Person
    | JobPosting
    | Product
    | Event
    | Place
    | Dataset
    | Filing
    | Award
    | Observation
    | Study
    | Compound
    | Taxon
    | Discussion
    | Document
    | Entity,
    Field(discriminator="kind"),
]

PRIMITIVE_TYPES: tuple[type[PrimitiveBase], ...] = (
    Publication,
    Organization,
    Person,
    JobPosting,
    Product,
    Event,
    Place,
    Dataset,
    Filing,
    Award,
    Observation,
    Study,
    Compound,
    Taxon,
    Discussion,
    Document,
    Entity,
)

PRIMITIVE_ADAPTER: TypeAdapter[Primitive] = TypeAdapter(Primitive)


@lru_cache(maxsize=1)
def primitive_catalog() -> dict[str, JsonValue]:
    return {
        "kinds": [primitive.model_fields["kind"].default for primitive in PRIMITIVE_TYPES],
        "schema": PRIMITIVE_ADAPTER.json_schema(),
    }
