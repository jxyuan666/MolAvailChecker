"""Resolve one molecule and verify ChemicalBook DOM evidence without an LLM."""
import re
from dataclasses import asdict
from rdkit import Chem
from rdkit.Chem.MolStandardize import rdMolStandardize
from urllib.parse import parse_qs, urljoin, urlsplit

if __package__:
    from .chem import identity
    from .chem.http import Session
else:
    from chem import identity
    from chem.http import Session

SUPPORTED = identity.SUPPORTED
_CAS = re.compile(r"[1-9][0-9]{1,6}-[0-9]{2}-[0-9]")


def _aliases(cid, session):
    response = session.get(f"{identity._BASE}/cid/{cid}/synonyms/JSON")
    if response.status_code == 404:
        return []
    info = identity._json(response).get("InformationList", {}).get("Information", [])
    if len(info) != 1 or info[0].get("CID") != cid:
        raise ValueError("Unexpected synonym record")
    return [s.strip() for s in info[0].get("Synonym", []) if isinstance(s, str) and s.strip()]


def equivalent(a, b):
    """Only accept same full InChI and same isomeric graph after proton transfer.
    No fragment removal, tautomer merging, stereochemistry or isotope stripping.
    """
    if (a.inchi, a.inchikey) != (b.inchi, b.inchikey):
        return False

    def graph(record):
        m = Chem.MolFromSmiles(record.smiles)
        if not m:
            raise ValueError("Invalid structure")
        n = rdMolStandardize.Uncharger().uncharge(m)
        return len(Chem.GetMolFrags(m)), Chem.GetFormalCharge(m), Chem.MolToSmiles(n)
    return graph(a) == graph(b)


def alternative_records(mol, session):
    data = identity._json(session.get(f"{identity._BASE}/inchikey/{mol.inchikey}/cids/JSON"))
    ids = data["IdentifierList"]["CID"]
    for cid in list(dict.fromkeys(ids))[:6]:
        if cid != mol.cid:
            other = identity.resolve("cid", str(cid), session)
            if equivalent(mol, other):
                yield other


def resolve(query, session):
    """Every input must independently identify the same compound. Keep verified CAS only."""
    pairs = [(k.lower().strip(), str(v).strip()) for k, v in query.items()
             if v is not None and str(v).strip()]
    if not pairs:
        raise ValueError("No molecule identifier")
    records = [identity.resolve(k, v, session) for k, v in pairs]
    mol = next((record for (k,_),record in zip(pairs,records) if k=="cid"), records[0])
    if any(other != mol and not equivalent(mol, other) for other in records):
        raise ValueError("Conflicting molecular identifiers")
    aliases = _aliases(mol.cid, session)
    mapped_cas = {v: r.cid for (k,v),r in zip(pairs,records) if k == "cas"}
    cas = list(mapped_cas)
    equivalents = {r.cid for r in records if r.cid != mol.cid}
    # Bound PubChem traffic for compounds with long lists of historical registry numbers.
    candidates = dict.fromkeys(s for s in aliases if _CAS.fullmatch(s) and s not in cas)
    for candidate in list(candidates)[:4]:
        try:
            mapped = identity._lookup("cas", candidate, session)
        except ValueError:
            continue
        if mapped == mol.cid:
            cas.append(candidate)
            mapped_cas[candidate] = mapped
    if not cas and "[" in mol.smiles and "+" in mol.smiles and "-" in mol.smiles:
        for other in alternative_records(mol, session):
            equivalents.add(other.cid)
            other_names = _aliases(other.cid, session)
            for candidate in [t for t in other_names if _CAS.fullmatch(t)][:4]:
                try:
                    mapped = identity._lookup("cas", candidate, session)
                except ValueError:
                    continue
                if mapped == other.cid:
                    mapped_cas[candidate] = mapped
                    cas.append(candidate)
                    break
            if cas:
                aliases = other_names + aliases
                break
    names = [v for k, v in pairs if k == "name"]
    if not names and aliases:
        # A synonym is a search hint only. Never accept a name as identity evidence.
        first = aliases[0]
        if not _CAS.fullmatch(first) and first != mol.inchikey:
            names.append(first)
    terms = list(dict.fromkeys(t for t in [*cas[:1], mol.name, *names, *cas[1:]] if t))
    if not terms:
        raise ValueError("No ChemicalBook search terms")
    return {**asdict(mol), "iupac_name": mol.name, "cas": cas, "terms": terms,
            "cas_source_cids": mapped_cas, "equivalent_cids": sorted(equivalents)}


def _match(fields, mol):
    cas = fields.get("cas", "") or fields.get("casno.", "") or fields.get("cas号", "")
    smiles = fields.get("smiles", "")
    key = fields.get("inchikey", "")
    evidence = []
    if cas:
        if cas not in mol["cas"]:
            return None
        mapped = mol.get("cas_source_cids", {}).get(cas, mol["cid"])
        evidence.append("cas_to_cid" if mapped == mol["cid"] else "cas_to_equivalent_cid")
    if smiles:
        try:
            if identity.canonical_smiles(smiles) != identity.canonical_smiles(mol["smiles"]):
                return None
        except ValueError:
            return None
        evidence.append("isomeric_smiles")
    if key:
        if key != mol["inchikey"]:
            return None
        evidence.append("inchikey")
    return ("+".join(evidence), cas) if evidence else None


def _directory(page_url, href, cbnumber, region):
    url = urlsplit(urljoin(page_url, href))
    path = "/productlist.aspx" if region == "domestic" else "/productlistgwgys.aspx"
    if (url.scheme == "https" and url.netloc in ("www.chemicalbook.com", "chemicalbook.com")
            and url.path.lower() == path and re.fullmatch(r"CB[0-9]+", cbnumber)
            and parse_qs(url.query, keep_blank_values=True) == {"cbn": [cbnumber]}):
        return url._replace(fragment="").geturl()
    return ""


_CARD = r"""cards => cards.map(card => {
    const fields = {};
    for (const tr of card.querySelectorAll("table.mbox tr")) {
        if (tr.cells.length !== 2) continue;
        const name = tr.cells[0].innerText.replace(/[：:\s]/g, "").toLowerCase();
        if (Object.hasOwn(fields, name)) return null;
        fields[name] = tr.cells[1].innerText.trim();
    }
    return {fields, text: card.innerText,
            links: Array.from(card.querySelectorAll("a[href]"), a => [a.innerText, a.getAttribute("href")])};
})"""


async def extract(page, mol):
    """Return one unambiguous product card. A directory count never implies an offer."""
    cards = page.locator("table.mid:visible")
    verified = []
    for index, card in enumerate(await cards.evaluate_all(_CARD)):
        if not card:
            continue
        fields = card["fields"]
        match = _match(fields, mol)
        if not match:
            continue
        cb = fields.get("cbnumber", "")
        result = dict(exact_match_en=True, structure_verified=any(k in match[0] for k in ("inchikey", "isomeric_smiles")), matched_cas=match[1], match=match[0],
                      cbnumber=cb, matched_name_en=fields.get("英文名称", ""),
                      supplier_urls=[], suppliers=[], evidence_text=card["text"])
        for region, label in (("domestic", "国内供应商"), ("foreign", "国外供应商")):
            count = re.search(label + r"\s*[(（]\s*([0-9]+)\s*[)）]", card["text"])
            result[region + "_suppliers_en"] = int(count[1]) if count else None
            result[region + "_url"] = ""
            for text, href in card["links"]:
                if not text.strip().startswith(label):
                    continue
                link = _directory(page.url, href, cb, region)
                if link:
                    result[region + "_url"] = link
                    result["supplier_urls"].append(link)
                    break
        verified.append((result, cards.nth(index)))
    if len(verified) != 1:
        return None, None
    result, locator = verified[0]
    result["suppliers"], _ = await extract_suppliers(locator, mol, page.url)
    return result, locator


_TABLES = r"""tables => tables.map(table => {
    const rows = Array.from(table.rows);
    if (!rows.length) return [];
    const headers = Array.from(rows[0].cells, cell => cell.innerText.trim().toLowerCase().replace(/[：:\s]/g, ""));
    if (new Set(headers).size !== headers.length) return [];
    return rows.slice(1).filter(r => r.cells.length === headers.length && r.getClientRects().length)
      .map(r => Object.fromEntries(Array.from(r.cells, (cell,i) => [headers[i], cell.innerText.trim()])));
})"""


async def extract_suppliers(page, mol, page_url=None):
    """Read explicit same-row CAS/structure, vendor, pack and price. Unknown layouts yield no claims."""
    url = page_url or page.url
    tables = page.locator("table:visible")
    offers = []
    matched_tables = []
    for index, rows in enumerate(await tables.evaluate_all(_TABLES)):
        for row in rows:
            vendor = row.get("供应商") or row.get("公司名称") or row.get("vendor") or row.get("supplier")
            if not vendor:
                continue
            match = _match(row, mol)
            if not match:
                continue
            raw = row.get("价格") or row.get("price") or ""
            amount = re.fullmatch(r"(USD|CNY|EUR|人民币|￥|€)?\s*([0-9]+(?:\.[0-9]+)?)", raw)
            currency = (amount[1] if amount else None) or row.get("currency") or row.get("币种", "")
            price = amount[2] if amount and float(amount[2]) > 0 else ""
            offers.append(dict(vendor=vendor, price=price, url=url, match=match[0],
                               currency={"￥": "CNY", "人民币": "CNY", "€": "EUR"}.get(currency, currency),
                               pack=row.get("包装") or row.get("规格") or row.get("pack", ""),
                               purity=row.get("纯度") or row.get("purity", ""),
                               sku=row.get("货号") or row.get("sku", ""),
                               availability="priced" if price else "listed"))
            if not matched_tables or matched_tables[-1] != index:
                matched_tables.append(index)
    return offers, tables.nth(matched_tables[0]) if len(matched_tables) == 1 else None
