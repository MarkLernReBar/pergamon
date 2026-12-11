from __future__ import annotations

from collections.abc import Mapping

from pydantic import JsonValue

from pergamon.errors import PrimitiveMappingError
from pergamon.primitive_utils import (
    PrimitiveMapperRegistry,
    as_dict,
    as_list,
    primitive_id,
    string_value,
)
from pergamon.primitives import Compound, Entity, Primitive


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


def _protein_name(record: dict[str, JsonValue]) -> str | None:
    description = as_dict(record.get("proteinDescription")) or {}
    recommended = as_dict(description.get("recommendedName")) or {}
    full_name = as_dict(recommended.get("fullName")) or {}
    return string_value(full_name.get("value"))


def _uniprot_protein(provider: str, record: dict[str, JsonValue]) -> Entity:
    accession = string_value(record.get("primaryAccession"))
    name = (
        _protein_name(record) or string_value(record.get("uniProtkbId")) or accession or "Protein"
    )
    organism = as_dict(record.get("organism")) or {}
    genes = as_list(record.get("genes")) or []
    gene_names: list[str] = []
    for gene_value in genes:
        gene = as_dict(gene_value)
        if not gene:
            continue
        gene_name = as_dict(gene.get("geneName")) or {}
        value = string_value(gene_name.get("value"))
        if value:
            gene_names.append(value)
    return Entity(
        id=primitive_id(provider, accession or name),
        provider=provider,
        title=name,
        name=name,
        entity_type="protein",
        summary=string_value(organism.get("scientificName")),
        identifiers={
            key: value
            for key, value in {
                "uniprot_accession": accession,
                "uniprot_id": string_value(record.get("uniProtkbId")),
                "gene": gene_names[0] if gene_names else None,
            }.items()
            if value
        },
        labels=gene_names,
        attributes=dict(record),
    )


def uniprot_proteins(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "UniProt data")
    if capability == "proteins.get":
        return [_uniprot_protein(provider, _require_dict(payload.get("protein"), "protein"))]
    results = _require_list(payload.get("results"), "UniProt results")
    return [_uniprot_protein(provider, _require_dict(item, "protein")) for item in results]


def _alphafold_prediction(provider: str, record: dict[str, JsonValue]) -> Entity:
    entry_id = string_value(record.get("entryId"))
    accession = string_value(record.get("uniprotAccession"))
    title = f"AlphaFold prediction {entry_id or accession or ''}".strip()
    return Entity(
        id=primitive_id(provider, entry_id or accession or title),
        provider=provider,
        title=title,
        name=title,
        entity_type="protein_structure",
        summary=f"Predicted structure for {accession}" if accession else None,
        url=f"https://alphafold.ebi.ac.uk/entry/{accession}" if accession else None,
        identifiers={
            key: value
            for key, value in {
                "alphafold_entry": entry_id,
                "uniprot_accession": accession,
            }.items()
            if value
        },
        attributes=dict(record),
    )


def alphafold_predictions(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "AlphaFold data")
    predictions = _require_list(payload.get("predictions"), "AlphaFold predictions")
    return [
        _alphafold_prediction(provider, _require_dict(item, "AlphaFold prediction"))
        for item in predictions
    ]


def _chembl_compound(provider: str, record: dict[str, JsonValue]) -> Compound:
    chembl_id = string_value(record.get("molecule_chembl_id"))
    name = string_value(record.get("pref_name")) or chembl_id or "Compound"
    properties = as_dict(record.get("molecule_properties")) or {}
    structures = as_dict(record.get("molecule_structures")) or {}
    molecular_weight = properties.get("molecular_weight")
    return Compound(
        id=primitive_id(provider, chembl_id or name),
        provider=provider,
        title=name,
        name=name,
        formula=string_value(properties.get("full_molformula")),
        molecular_weight=float(molecular_weight)
        if isinstance(molecular_weight, (int, float))
        else None,
        smiles=string_value(structures.get("canonical_smiles")),
        identifiers={"chembl": chembl_id} if chembl_id else {},
        attributes=dict(record),
    )


def chembl_molecules(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "ChEMBL data")
    if capability == "molecules.get":
        return [_chembl_compound(provider, _require_dict(payload.get("molecule"), "molecule"))]
    molecules = _require_list(payload.get("molecules"), "ChEMBL molecules")
    return [_chembl_compound(provider, _require_dict(item, "molecule")) for item in molecules]


def _pubchem_compound(provider: str, record: dict[str, JsonValue]) -> Compound:
    cid = string_value(record.get("CID"))
    name = string_value(record.get("IUPACName")) or (f"PubChem CID {cid}" if cid else "Compound")
    molecular_weight = record.get("MolecularWeight")
    return Compound(
        id=primitive_id(provider, cid or name),
        provider=provider,
        title=name,
        name=name,
        formula=string_value(record.get("MolecularFormula")),
        molecular_weight=float(molecular_weight)
        if isinstance(molecular_weight, (int, float))
        else None,
        smiles=string_value(record.get("CanonicalSMILES")),
        identifiers={"pubchem_cid": cid} if cid else {},
        attributes=dict(record),
    )


def pubchem_compounds(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "PubChem data")
    properties = _require_list(payload.get("properties"), "PubChem properties")
    return [
        _pubchem_compound(provider, _require_dict(item, "PubChem compound")) for item in properties
    ]


def register(registry: PrimitiveMapperRegistry) -> None:
    registry.register("uniprot", "proteins.search", uniprot_proteins)
    registry.register("uniprot", "proteins.get", uniprot_proteins)
    registry.register("alphafold", "predictions.get", alphafold_predictions)
    registry.register("chembl", "molecules.search", chembl_molecules)
    registry.register("chembl", "molecules.get", chembl_molecules)
    registry.register("pubchem", "compounds.search", pubchem_compounds)
    registry.register("pubchem", "compounds.get", pubchem_compounds)
