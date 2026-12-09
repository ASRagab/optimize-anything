import json
from pathlib import Path


def load_dataset(path: str) -> list[dict]:
    rows: list[dict] = []
    try:
        with Path(path).open(encoding="utf-8") as source:
            for number, line in enumerate(source, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as error:
                    raise ValueError(f"Invalid JSON in dataset '{path}' at line {number}: {error.msg}") from error
                if not isinstance(row, dict):
                    raise ValueError(f"Invalid record in dataset '{path}' at line {number}: expected JSON object")
                if len(rows) == 10_000:
                    raise ValueError(f"Dataset '{path}' has too many records: maximum 10000")
                rows.append(row)
    except UnicodeDecodeError as error:
        raise ValueError(f"Dataset '{path}' is not valid UTF-8") from error
    except OSError as error:
        raise ValueError(f"Failed to read dataset '{path}': {error}") from error
    return rows
