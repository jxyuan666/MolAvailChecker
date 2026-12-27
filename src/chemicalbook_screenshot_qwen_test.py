"""Compatibility entry point using the same guarded queue as the batch CLI."""
from batch_smiles_availability_lookup import main

if __name__ == "__main__":
    raise SystemExit(main("siliconflow", "fast"))
