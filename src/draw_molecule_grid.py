import argparse
import csv
import math
import re

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from rdkit import Chem
from rdkit.Chem import AllChem, Draw


def resolve_path(value):
    path = Path(value)
    if path.is_absolute():
        return path
    return Path.cwd() / path


def parse_scaler(value):
    match = re.fullmatch(r"\s*(\d+)\s*[*xX]\s*(\d+)\s*", value or "")
    if not match:
        raise ValueError("--scaler must look like 5*4 or 5x4")
    cols = int(match.group(1))
    rows = int(match.group(2))
    if cols <= 0 or rows <= 0:
        raise ValueError("--scaler values must be positive")
    return cols, rows


def load_records(input_csv, cid_column, smiles_column):
    records = []
    with open(input_csv, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [name for name in (cid_column, smiles_column) if name not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"Missing columns: {', '.join(missing)}")
        for row in reader:
            cid = (row.get(cid_column) or "").strip()
            smiles = (row.get(smiles_column) or "").strip()
            if smiles:
                records.append({"cid": cid, "smiles": smiles})
    return records


def load_font(size):
    for name in ("arial.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def draw_page(records, cols, rows, cell_w, cell_h, mol_w, mol_h, font):
    image = Image.new("RGB", (cols * cell_w, rows * cell_h), "white")
    draw = ImageDraw.Draw(image)
    total_cells = cols * rows

    for idx in range(total_cells):
        x0 = (idx % cols) * cell_w
        y0 = (idx // cols) * cell_h
        draw.rectangle([x0 + 8, y0 + 8, x0 + cell_w - 8, y0 + cell_h - 8], outline=(30, 30, 30), width=2)
        if idx >= len(records):
            continue

        rec = records[idx]
        mol = Chem.MolFromSmiles(rec["smiles"])
        if mol is None:
            draw.text((x0 + 24, y0 + cell_h // 2), "Invalid SMILES", fill=(180, 0, 0), font=font)
            continue

        AllChem.Compute2DCoords(mol)
        mol_img = Draw.MolToImage(mol, size=(mol_w, mol_h), kekulize=True)
        image.paste(mol_img, (x0 + (cell_w - mol_w) // 2, y0 + 18))

        label = f"CID {rec['cid']}" if rec["cid"] else "CID"
        bbox = draw.textbbox((0, 0), label, font=font)
        text_w = bbox[2] - bbox[0]
        draw.text((x0 + (cell_w - text_w) / 2, y0 + cell_h - 48), label, fill=(0, 0, 0), font=font)

    return image


def render_grids(args):
    cols, rows = parse_scaler(args.scaler)
    input_csv = resolve_path(args.input_csv)
    output_dir = resolve_path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    records = load_records(input_csv, args.cid_column, args.smiles_column)
    if not records:
        raise SystemExit("No valid SMILES records found.")

    cell_w = args.cell_width
    cell_h = args.cell_height
    mol_w = max(100, cell_w - 40)
    mol_h = max(100, cell_h - 85)
    font = load_font(args.font_size)
    per_page = cols * rows
    page_count = math.ceil(len(records) / per_page)

    outputs = []
    for page_index in range(page_count):
        start = page_index * per_page
        subset = records[start:start + per_page]
        image = draw_page(subset, cols, rows, cell_w, cell_h, mol_w, mol_h, font)
        output_path = output_dir / f"{args.output_prefix}_{page_index + 1:02d}.png"
        image.save(output_path, dpi=(args.dpi, args.dpi))
        outputs.append(output_path)
        print(output_path.resolve())

    print(f"molecule_count={len(records)}")
    print(f"page_count={len(outputs)}")


def parse_args():
    parser = argparse.ArgumentParser(description="Draw CID-labeled molecule grid images from a CSV file.")
    parser.add_argument("--input-csv", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--scaler", default="5*4", help="Grid scale per image, for example 5*4 or 5x4.")
    parser.add_argument("--cid-column", default="cid")
    parser.add_argument("--smiles-column", default="smiles")
    parser.add_argument("--output-prefix", default="molecule_grid")
    parser.add_argument("--cell-width", type=int, default=420)
    parser.add_argument("--cell-height", type=int, default=330)
    parser.add_argument("--font-size", type=int, default=20)
    parser.add_argument("--dpi", type=int, default=220)
    return parser.parse_args()


def main():
    render_grids(parse_args())


if __name__ == "__main__":
    main()
