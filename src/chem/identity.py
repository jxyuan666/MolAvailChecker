"""Resolve a single explicit identifier to a PubChem compound, failing closed."""
import re
from urllib.parse import quote

from rdkit import Chem

from .models import Molecule

_BASE = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound"
_IDENTIFIERS = {
    "cas": "CAS",
    "chembl": "ChEMBL ID",
    "chebi": "ChEBI ID",
    "drugbank": "DrugBank ID",
    "kegg": "KEGG ID",
    "hmdb": "HMDB ID",
    "unii": "UNII",
    "wikidata": "Wikidata",
}
SUPPORTED = ("cid", "smiles", "inchi", "inchikey", "name", *_IDENTIFIERS)
_KEY = re.compile(r"[A-Z]{14}-[A-Z]{10}-[A-Z]")


def canonical_smiles(value: str) -> str:
    """Retain isotope, stereo, charge and all fragments. Ignore atom map labels."""
    params = Chem.SmilesParserParams()
    params.parseName = False
    params.allowCXSMILES = False
    mol = Chem.MolFromSmiles(value.strip(), params)
    if not mol or not mol.GetNumAtoms() or any(not a.GetAtomicNum() for a in mol.GetAtoms()):
        raise ValueError("Invalid or non-specific SMILES")
    for atom in mol.GetAtoms():
        atom.SetAtomMapNum(0)
    return Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)


def _validate_cas(value):
    if not re.fullmatch(r"[1-9][0-9]{1,6}-[0-9]{2}-[0-9]", value):
        raise ValueError("Invalid CAS number")
    digits = value.replace("-", "")
    checksum = sum(i * int(d) for i, d in enumerate(digits[-2::-1], 1))
    if checksum % 10 != int(digits[-1]):
        raise ValueError("Invalid CAS checksum")


def _json(response):
    if response.status_code == 404:
        raise ValueError("PubChem found no matching record")
    response.raise_for_status()
    obj = response.json()
    if not isinstance(obj, dict):
        raise ValueError("Invalid PubChem response")
    return obj


def _lookup(kind, value, session):
    if kind == "cid":
        if not re.fullmatch(r"[1-9][0-9]*", value):
            raise ValueError("Expected one positive integer CID")
        return int(value)
    if kind == "inchikey":
        if not _KEY.fullmatch(value):
            raise ValueError("Expected a complete InChIKey")
        response = session.get(f"{_BASE}/inchikey/{value}/cids/JSON")
    elif kind in _IDENTIFIERS:
        if kind == "cas":
            _validate_cas(value)
        if value in {".", ".."} or "," in value or "/" in value:
            raise ValueError("Expected one database identifier")
        response = session.get(
            f"{_BASE}/identifier/{quote(value, safe='')}/cids/JSON",
            params={"identifier_type": _IDENTIFIERS[kind]},
        )
    else:
        # Form encoding preserves slashes, stereo markers, charges and Unicode.
        response = session.post(
            f"{_BASE}/{kind}/cids/JSON", data={kind: value},
            params={"name_type": "complete"} if kind == "name" else {},
        )
    try:
        ids = _json(response)["IdentifierList"]["CID"]
        if not isinstance(ids, list) or any(type(cid) is not int or cid < 1 for cid in ids):
            raise ValueError("Invalid PubChem CID list")
    except (KeyError, TypeError) as exc:
        raise ValueError("Missing PubChem CID list") from exc
    unique = sorted(set(ids))
    if not unique:
        raise ValueError("No PubChem CID")
    if len(unique) != 1:
        raise ValueError(f"Ambiguous {kind}, {len(unique)} PubChem CIDs including {unique[:10]}")
    return unique[0]


def resolve(kind: str, value: str, session) -> Molecule:
    """Resolve using PUG REST. The caller supplies a rate-limited HTTP session."""
    kind, value = kind.strip().lower(), value.strip()
    if kind not in SUPPORTED or not value:
        raise ValueError("Expected a supported identifier type and a nonempty value")
    if kind == "inchikey":
        value = value.upper()
    if kind == "smiles":
        structure = canonical_smiles(value)
    cid = _lookup(kind, value, session)
    url = f"{_BASE}/cid/{cid}/property/SMILES,InChIKey,InChI,IUPACName/JSON"
    try:
        rows = _json(session.get(url))["PropertyTable"]["Properties"]
        if not isinstance(rows, list) or len(rows) != 1 or rows[0]["CID"] != cid:
            raise ValueError("PubChem returned a different CID or multiple records")
        row = rows[0]
        mol = Molecule(cid, row["InChIKey"], row["SMILES"], row["InChI"], row.get("IUPACName", ""))
        if not (_KEY.fullmatch(mol.inchikey) and mol.inchi.startswith("InChI=") and mol.smiles):
            raise ValueError("Incomplete PubChem structure")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Incomplete PubChem structure") from exc
    if kind == "smiles" and structure != canonical_smiles(mol.smiles):
        raise ValueError(f"SMILES structure changed in PubChem CID {cid}")
    if kind == "inchikey" and mol.inchikey != value:
        raise ValueError(f"InChIKey mismatch for PubChem CID {cid}")
    if kind == "inchi" and mol.inchi != value:
        raise ValueError(f"InChI mismatch for PubChem CID {cid}")
    return mol
