from dataclasses import dataclass

@dataclass(frozen=True)
class Molecule:
    cid: int
    inchikey: str
    smiles: str
    inchi: str
    name: str = ""
