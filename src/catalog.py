"""Independent PubChem directory leads. Does not use the ChemicalBook browser."""
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests
import chemist


def sources(cid, session):
    link = f"https://pubchem.ncbi.nlm.nih.gov/rest/pug_view/categories/compound/{cid}/JSON"
    response = session.get(link)
    response.raise_for_status()
    doc = response.json()["SourceCategories"]
    if doc["RecordType"] != "CID" or doc["RecordNumber"] != cid:
        raise ValueError("Unexpected PubChem record")
    for group in doc["Categories"]:
        if group["Category"] == "Chemical Vendors":
            for entry in group["Sources"]:
                sid = int(entry["SID"])
                url = entry.get("SourceRecordURL") or ""
                if urlsplit(url).scheme not in ("http", "https"):
                    url = f"https://pubchem.ncbi.nlm.nih.gov/substance/{sid}"
                yield dict(vendor=entry["SourceName"].strip(), sku=entry.get("RegistryID", ""),
                           sid=sid, url=url, source_cid=cid, source=link, availability="listed",
                           price=None, stock=None)


def run(tasks, output, save):
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("Choose a new output directory for PubChem leads")
    summary = []
    with chemist.Session() as session:
        for index, query in tasks:
            row = dict(row=index, query=query, provider="PubChem", leads=[], errors=[])
            try:
                mol = chemist.resolve(query, session)
                row["molecule"] = mol
                for cid in [mol["cid"], *mol["equivalent_cids"]]:
                    try:
                        for entry in sources(cid, session):
                            entry["match"] = "cid" if cid == mol["cid"] else "equivalent_cid"
                            row["leads"].append(entry)
                    except (ValueError, KeyError, requests.RequestException) as exc:
                        row["errors"].append(f"{cid}: {exc}")
            except (ValueError, KeyError, requests.RequestException) as exc:
                row["errors"].append(str(exc))
            row["checked_at"] = datetime.now(timezone.utc).isoformat()
            folder = output / f"row_{index:04d}"
            folder.mkdir()
            save(folder / "result.json", row)
            summary.append(dict(row=index, cid=row.get("molecule", {}).get("cid"), errors=row["errors"],
                                cas=row.get("molecule", {}).get("cas", []), records=len(row["leads"]),
                                vendors=len({v["vendor"] for v in row["leads"]})))
            print(summary[-1], flush=True)
            save(output / "batch_summary.json", {"provider":"PubChem", "rows":summary})
    return int(any(r["errors"] for r in summary))
