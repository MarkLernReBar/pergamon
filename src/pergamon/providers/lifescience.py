from __future__ import annotations

from typing import cast
from urllib.parse import quote

from pydantic import BaseModel, Field

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, identified, optional_int


class UniProtSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=1_000)
    size: int = Field(default=20, ge=1, le=500)


class UniProtAccessionOptions(BaseModel):
    accession: str = Field(pattern=r"^[A-Za-z0-9]{6,15}$")


class AlphaFoldOptions(BaseModel):
    qualifier: str = Field(min_length=1, max_length=100)


class ChEMBLSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)


class ChEMBLMoleculeOptions(BaseModel):
    chembl_id: str = Field(pattern=r"^[Cc][Hh][Ee][Mm][Bb][Ll]\d+$")


class PubChemSearchOptions(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    limit: int = Field(default=20, ge=1, le=100)


class PubChemCompoundOptions(BaseModel):
    cid: int = Field(ge=1)


class UniProtAdapter(SourceAdapter):
    provider_id = "uniprot"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="UniProt",
            description="Search UniProtKB and retrieve protein records.",
            homepage="https://www.uniprot.org",
            license="CC BY 4.0",
            attribution="UniProt Consortium",
            capabilities=(
                CapabilityDescriptor(
                    id="proteins.search",
                    summary="Search UniProtKB entries.",
                    input_model=UniProtSearchOptions,
                ),
                CapabilityDescriptor(
                    id="proteins.get",
                    summary="Get one UniProtKB entry by accession.",
                    input_model=UniProtAccessionOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "proteins.search":
            return await self._search(cast(UniProtSearchOptions, options))
        if capability_id == "proteins.get":
            return await self._get(cast(UniProtAccessionOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: UniProtSearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://rest.uniprot.org/uniprotkb/search",
            allowed_hosts=("rest.uniprot.org",),
            params={"query": options.query, "format": "json", "size": options.size},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="UniProt search")
        results = as_list(payload.get("results"), context="UniProt results")
        total_text = result.header("x-total-results")
        total = int(total_text) if total_text and total_text.isdigit() else None
        return AdapterResult(
            data={"results": results, "count": len(results), "total": total},
            source_urls=[result.url],
            page=Page(next_cursor=None, total=total),
            license="CC BY 4.0",
            attribution="UniProt Consortium",
        )

    async def _get(self, options: UniProtAccessionOptions) -> AdapterResult:
        accession = options.accession.upper()
        result = await self._http.get(
            f"https://rest.uniprot.org/uniprotkb/{accession}",
            allowed_hosts=("rest.uniprot.org",),
            params={"format": "json"},
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"UniProt accession not found: {accession}")
        ensure_success(result, provider=self.provider_id)
        record = as_object(result.json(), context="UniProt entry")
        return AdapterResult(
            data={"protein": identified(record, "primaryAccession", context="UniProt entry")},
            source_urls=[result.url],
            license="CC BY 4.0",
            attribution="UniProt Consortium",
        )


class AlphaFoldAdapter(SourceAdapter):
    provider_id = "alphafold"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="AlphaFold Protein Structure Database",
            description="Retrieve predicted protein structures and confidence metadata.",
            homepage="https://alphafold.ebi.ac.uk",
            license="CC BY 4.0",
            attribution="AlphaFold DB / EMBL-EBI and Google DeepMind",
            capabilities=(
                CapabilityDescriptor(
                    id="predictions.get",
                    summary="Get AlphaFold predictions by UniProt/model qualifier.",
                    input_model=AlphaFoldOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "predictions.get":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        prediction = cast(AlphaFoldOptions, options)
        result = await self._http.get(
            f"https://alphafold.ebi.ac.uk/api/prediction/{quote(prediction.qualifier, safe='')}",
            allowed_hosts=("alphafold.ebi.ac.uk",),
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"AlphaFold prediction not found: {prediction.qualifier}")
        ensure_success(result, provider=self.provider_id)
        predictions = as_list(result.json(), context="AlphaFold predictions")
        if not predictions:
            raise ResourceNotFound(f"AlphaFold prediction not found: {prediction.qualifier}")
        return AdapterResult(
            data={"predictions": predictions, "count": len(predictions)},
            source_urls=[result.url],
            license="CC BY 4.0",
            attribution="AlphaFold DB / EMBL-EBI and Google DeepMind",
        )


class ChEMBLAdapter(SourceAdapter):
    provider_id = "chembl"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="ChEMBL",
            description="Search ChEMBL molecules and retrieve compound records.",
            homepage="https://www.ebi.ac.uk/chembl",
            license="CC BY-SA 3.0",
            attribution="ChEMBL / EMBL-EBI",
            capabilities=(
                CapabilityDescriptor(
                    id="molecules.search",
                    summary="Search ChEMBL molecules.",
                    input_model=ChEMBLSearchOptions,
                ),
                CapabilityDescriptor(
                    id="molecules.get",
                    summary="Get one ChEMBL molecule by ChEMBL id.",
                    input_model=ChEMBLMoleculeOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "molecules.search":
            return await self._search(cast(ChEMBLSearchOptions, options))
        if capability_id == "molecules.get":
            return await self._get(cast(ChEMBLMoleculeOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: ChEMBLSearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://www.ebi.ac.uk/chembl/api/data/molecule.json",
            allowed_hosts=("www.ebi.ac.uk",),
            params={
                "search": options.query,
                "limit": options.limit,
                "offset": options.offset,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="ChEMBL search")
        molecules = as_list(payload.get("molecules"), context="ChEMBL molecules")
        page_meta = as_object(payload.get("page_meta"), context="ChEMBL page metadata")
        total = optional_int(page_meta.get("total_count"))
        next_cursor = None
        if total is not None and options.offset + len(molecules) < total:
            next_cursor = str(options.offset + options.limit)
        return AdapterResult(
            data={
                "molecules": molecules,
                "count": len(molecules),
                "total": total,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            license="CC BY-SA 3.0",
            attribution="ChEMBL / EMBL-EBI",
        )

    async def _get(self, options: ChEMBLMoleculeOptions) -> AdapterResult:
        chembl_id = options.chembl_id.upper()
        result = await self._http.get(
            f"https://www.ebi.ac.uk/chembl/api/data/molecule/{chembl_id}.json",
            allowed_hosts=("www.ebi.ac.uk",),
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"ChEMBL molecule not found: {chembl_id}")
        ensure_success(result, provider=self.provider_id)
        record = as_object(result.json(), context="ChEMBL molecule")
        return AdapterResult(
            data={"molecule": identified(record, "molecule_chembl_id", context="ChEMBL molecule")},
            source_urls=[result.url],
            license="CC BY-SA 3.0",
            attribution="ChEMBL / EMBL-EBI",
        )


class PubChemAdapter(SourceAdapter):
    provider_id = "pubchem"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="PubChem",
            description="Search PubChem compounds by name and retrieve computed properties.",
            homepage="https://pubchem.ncbi.nlm.nih.gov",
            license="NCBI data use policies; source annotations vary",
            attribution="PubChem / U.S. National Library of Medicine",
            capabilities=(
                CapabilityDescriptor(
                    id="compounds.search",
                    summary="Find PubChem compounds by name and return properties.",
                    input_model=PubChemSearchOptions,
                ),
                CapabilityDescriptor(
                    id="compounds.get",
                    summary="Get computed properties for one PubChem CID.",
                    input_model=PubChemCompoundOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "compounds.search":
            return await self._search(cast(PubChemSearchOptions, options))
        if capability_id == "compounds.get":
            return await self._get(cast(PubChemCompoundOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _properties_by_path(self, path: str) -> AdapterResult:
        result = await self._http.get(
            f"https://pubchem.ncbi.nlm.nih.gov/rest/pug/{path}",
            allowed_hosts=("pubchem.ncbi.nlm.nih.gov",),
        )
        if result.status_code == 404:
            raise ResourceNotFound("PubChem compound not found")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="PubChem properties")
        table = as_object(payload.get("PropertyTable"), context="PubChem property table")
        properties = as_list(table.get("Properties"), context="PubChem properties")
        return AdapterResult(
            data={"properties": properties, "count": len(properties)},
            source_urls=[result.url],
            attribution="PubChem / U.S. National Library of Medicine",
        )

    async def _search(self, options: PubChemSearchOptions) -> AdapterResult:
        name = quote(options.name, safe="")
        result = await self._properties_by_path(
            f"compound/name/{name}/property/"
            "MolecularFormula,MolecularWeight,IUPACName,CanonicalSMILES/JSON"
        )
        properties = result.data.get("properties") if isinstance(result.data, dict) else None
        limited = properties[: options.limit] if isinstance(properties, list) else []
        return AdapterResult(
            data={"properties": limited, "count": len(limited)},
            source_urls=result.source_urls,
            attribution="PubChem / U.S. National Library of Medicine",
        )

    async def _get(self, options: PubChemCompoundOptions) -> AdapterResult:
        return await self._properties_by_path(
            f"compound/cid/{options.cid}/property/"
            "MolecularFormula,MolecularWeight,IUPACName,CanonicalSMILES/JSON"
        )
