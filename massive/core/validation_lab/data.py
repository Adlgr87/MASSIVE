# Typed, fail-closed loading of MASSIVE validation case series.

from __future__ import annotations

import csv
import json
import math
import re
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from numbers import Integral, Real
from pathlib import Path
from typing import Any

import numpy as np

_ISO_WEEK = re.compile(r"^(\d{4})-W(\d{2})$")
_SUPPORTED_OPERATORS = {"std(opinion)", "std(opinion)/1.0"}
_SYNTHETIC_DATA_TYPES = {"synthetic", "simulated", "fixture"}


def _is_synthetic(meta: dict[str, Any]) -> bool:
    if bool(meta.get("is_synthetic", False)):
        return True
    data_type = meta.get("data_type")
    return isinstance(data_type, str) and data_type.strip().lower() in _SYNTHETIC_DATA_TYPES


@dataclass(frozen=True)
class CaseSeries:
    "One observable time series with source dates, typed values, and provenance."

    case_id: str
    country: str
    target_variable: str
    target_units: str
    observation_operator: str
    dates: np.ndarray
    values: np.ndarray
    extra: dict[str, np.ndarray]
    meta: dict[str, Any]
    path: Path

    @property
    def directory(self) -> Path:
        "Directory containing the case metadata and time series."
        return self.path.parent

    @property
    def meta_path(self) -> Path:
        """Path to the case metadata file."""
        return self.directory / "meta.json"

    @property
    def is_synthetic(self) -> bool:
        """Whether metadata declares synthetic, simulated, or fixture data."""
        return _is_synthetic(self.meta)


def _normalize_operator(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("observation_operator must be a string")
    normalized = " ".join(value.split())
    if not normalized:
        raise ValueError("observation_operator must not be empty")
    return normalized


def _compact_operator(value: str) -> str:
    return re.sub(r"\s+", "", value)


def operator_supported(case: CaseSeries) -> bool:
    "Return whether the compact simulator implements the declared operator."
    return _compact_operator(case.observation_operator) in _SUPPORTED_OPERATORS


def _parse_date(value: Any) -> np.datetime64:
    text = str(value).strip()
    if not text:
        raise ValueError("date must not be empty")
    week = _ISO_WEEK.fullmatch(text)
    try:
        if week:
            year, week_number = (int(part) for part in week.groups())
            parsed = date.fromisocalendar(year, week_number, 1)
        else:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            parsed_ns = np.datetime64(text, "D")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid date {value!r}") from exc
        if np.isnat(parsed_ns):
            raise ValueError(f"invalid date {value!r}") from None
        return parsed_ns.astype("datetime64[D]")
    return np.datetime64(parsed, "D")


def _chronological_order(dates: np.ndarray) -> np.ndarray:
    parsed = np.asarray([_parse_date(value) for value in dates], dtype="datetime64[D]")
    return np.argsort(parsed, kind="stable")


def _required_text(meta: dict[str, Any], key: str, path: Path) -> str:
    value = meta.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path}: {key} must be a non-empty string")
    return value.strip()


def _file_sha256(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _extra_array(rows: list[dict[str, str]], column: str) -> np.ndarray:
    raw = [row[column] for row in rows]
    try:
        numeric = [float(value) for value in raw]
    except ValueError:
        return np.asarray(raw, dtype=str)
    if all(math.isfinite(value) for value in numeric):
        return np.asarray(numeric, dtype=float)
    return np.asarray(raw, dtype=str)


def _read_case(case_dir: Path) -> CaseSeries:
    meta_path = case_dir / "meta.json"
    series_path = case_dir / "timeseries.csv"
    try:
        with meta_path.open(encoding="utf-8") as handle:
            meta = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read valid metadata at {meta_path}: {exc}") from exc
    if not isinstance(meta, dict):
        raise ValueError(f"{meta_path}: metadata must be a JSON object")

    case_id = meta.get("case_id", case_dir.name)
    if not isinstance(case_id, str) or not case_id.strip():
        raise ValueError(f"{meta_path}: case_id must be a non-empty string")
    country = meta.get("country", "")
    if not isinstance(country, str):
        raise ValueError(f"{meta_path}: country must be a string")
    target_variable = _required_text(meta, "target_variable", meta_path)
    target_units = _required_text(meta, "target_units", meta_path)
    observation_operator = _normalize_operator(meta.get("observation_operator"))

    rows: list[dict[str, str]] = []
    try:
        with series_path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.reader(handle)
            try:
                header = [name.strip() for name in next(reader)]
            except StopIteration as exc:
                raise ValueError(f"{series_path}: missing CSV header") from exc
            if not header or any(not name for name in header):
                raise ValueError(f"{series_path}: CSV header contains an empty column")
            if len(set(header)) != len(header):
                raise ValueError(f"{series_path}: CSV header contains duplicate columns")

            date_column = next(
                (name for name in ("date", "timestamp", "time") if name in header), None
            )
            value_column = next(
                (name for name in ("P", target_variable, "value") if name in header), None
            )
            if date_column is None or value_column is None:
                raise ValueError(
                    f"{series_path}: required columns are date and P "
                    f"(target variable {target_variable!r})"
                )
            extra_columns = [name for name in header if name not in {date_column, value_column}]
            for line_number, raw_row in enumerate(reader, start=2):
                if not raw_row or all(not value.strip() for value in raw_row):
                    continue
                if len(raw_row) != len(header):
                    raise ValueError(
                        f"{series_path}:{line_number}: expected {len(header)} columns, "
                        f"found {len(raw_row)}"
                    )
                rows.append(dict(zip(header, raw_row, strict=True)))
    except (OSError, csv.Error) as exc:
        raise ValueError(f"cannot read valid time series at {series_path}: {exc}") from exc

    if not rows:
        raise ValueError(f"{series_path}: time series has no observations")

    dates: list[str] = []
    parsed_dates: list[np.datetime64] = []
    values: list[float] = []
    seen_dates: set[np.datetime64] = set()
    for line_number, row in enumerate(rows, start=2):
        label = row[date_column].strip()
        try:
            parsed_date = _parse_date(label)
        except ValueError as exc:
            raise ValueError(f"{series_path}:{line_number}: {exc}") from exc
        if parsed_date in seen_dates:
            raise ValueError(f"{series_path}:{line_number}: duplicate date {label!r}")
        seen_dates.add(parsed_date)
        try:
            value = float(row[value_column])
        except ValueError as exc:
            raise ValueError(
                f"{series_path}:{line_number}: {value_column} must be numeric"
            ) from exc
        if not math.isfinite(value):
            raise ValueError(f"{series_path}:{line_number}: {value_column} must be finite")
        dates.append(label)
        parsed_dates.append(parsed_date)
        values.append(value)

    for key in ("n_observations", "n_timesteps"):
        if key in meta:
            declared = meta[key]
            if isinstance(declared, bool) or not isinstance(declared, Integral):
                raise ValueError(f"{meta_path}: {key} must be an integer")
            if int(declared) != len(values):
                raise ValueError(f"{meta_path}: {key}={declared} does not match {len(values)} rows")

    order = np.argsort(np.asarray(parsed_dates), kind="stable")
    extra = {column: _extra_array(rows, column)[order] for column in extra_columns}
    meta["is_synthetic"] = _is_synthetic(meta)
    return CaseSeries(
        case_id=case_id.strip(),
        country=country.strip(),
        target_variable=target_variable,
        target_units=target_units,
        observation_operator=observation_operator,
        dates=np.asarray(dates, dtype=str)[order],
        values=np.asarray(values, dtype=float)[order],
        extra=extra,
        meta=meta,
        path=series_path,
    )


def _case_directories(root: Path) -> list[Path]:
    if not root.is_dir():
        raise ValueError(f"dataset root is not a directory: {root}")
    if (root / "meta.json").exists() or (root / "timeseries.csv").exists():
        return [root]
    directories = sorted(
        (child for child in root.iterdir() if child.is_dir() and not child.name.startswith(".")),
        key=lambda child: child.name,
    )
    if not directories:
        raise ValueError(f"dataset root contains no case directories: {root}")
    return directories


def load_cases(
    root: Path,
    target_variable: str | None = None,
    strict: bool = True,
) -> list[CaseSeries]:
    "Load separate case series, optionally restricting to one semantic target."

    if target_variable is not None:
        if not isinstance(target_variable, str) or not target_variable.strip():
            raise ValueError("target_variable must be a non-empty string or None")
        target_variable = target_variable.strip()
    root = Path(root)
    try:
        directories = _case_directories(root)
    except (OSError, ValueError):
        if strict:
            raise
        return []

    cases: list[CaseSeries] = []
    seen_ids: set[str] = set()
    for case_dir in directories:
        try:
            case = _read_case(case_dir)
        except (OSError, ValueError):
            if strict:
                raise
            continue
        if target_variable is not None and case.target_variable != target_variable:
            continue
        if case.case_id in seen_ids:
            message = f"duplicate case_id {case.case_id!r} in {case_dir}"
            if strict:
                raise ValueError(message)
            continue
        seen_ids.add(case.case_id)
        cases.append(case)

    if strict and not cases:
        suffix = f" for target {target_variable!r}" if target_variable else ""
        raise ValueError(f"no valid cases{suffix} in {root}")
    return sorted(
        cases,
        key=lambda case: (
            case.target_variable,
            _compact_operator(case.observation_operator),
            case.case_id,
        ),
    )


def temporal_split(
    case: CaseSeries,
    train_fraction: float,
    min_train: int,
) -> tuple[np.ndarray, np.ndarray, int]:
    "Return chronological train and holdout indices plus the training count."

    if isinstance(train_fraction, bool) or not isinstance(train_fraction, Real):
        raise ValueError("train_fraction must be a real number")
    fraction = float(train_fraction)
    if not math.isfinite(fraction) or not 0.0 < fraction < 1.0:
        raise ValueError("train_fraction must be strictly between 0 and 1")
    if isinstance(min_train, bool) or not isinstance(min_train, Integral):
        raise ValueError("min_train must be an integer")
    minimum = int(min_train)
    if minimum < 1:
        raise ValueError("min_train must be at least 1")

    dates = np.asarray(case.dates)
    values = np.asarray(case.values)
    if dates.ndim != 1 or values.ndim != 1 or len(dates) != len(values):
        raise ValueError("case dates and values must be aligned one-dimensional arrays")
    n_points = len(values)
    if n_points < minimum + 1:
        raise ValueError(
            f"case {case.case_id!r} has {n_points} points; need at least "
            f"min_train + 1 = {minimum + 1}"
        )

    order = _chronological_order(dates)
    n_train = max(minimum, int(math.floor(n_points * fraction)))
    n_train = min(n_train, n_points - 1)
    return order[:n_train], order[n_train:], n_train


def case_manifest(root: Path) -> dict[str, Any]:
    "Return a deterministic manifest of cases, observables, and input files."

    root = Path(root)
    cases = load_cases(root, strict=True)
    file_hashes: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            file_hashes[path.relative_to(root).as_posix()] = _file_sha256(path)

    entries: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], list[str]] = {}
    targets: dict[str, list[str]] = {}
    unsupported: list[dict[str, str]] = []
    for case in cases:
        supported = operator_supported(case)
        case_files = sorted(
            path.relative_to(root).as_posix()
            for path in case.directory.rglob("*")
            if path.is_file()
        )
        entries.append(
            {
                "case_id": case.case_id,
                "country": case.country,
                "target_variable": case.target_variable,
                "target_units": case.target_units,
                "observation_operator": case.observation_operator,
                "operator_supported": supported,
                "n_observations": len(case.values),
                "first_date": str(case.dates[0]),
                "last_date": str(case.dates[-1]),
                "is_synthetic": case.is_synthetic,
                "path": case.path.relative_to(root).as_posix(),
                "meta_path": case.meta_path.relative_to(root).as_posix(),
                "files": case_files,
            }
        )
        groups.setdefault((case.target_variable, case.observation_operator), []).append(
            case.case_id
        )
        targets.setdefault(case.target_variable, []).append(case.case_id)
        if not supported:
            unsupported.append(
                {
                    "case_id": case.case_id,
                    "observation_operator": case.observation_operator,
                }
            )

    return {
        "root": str(root),
        "n_cases": len(cases),
        "n_supported": sum(entry["operator_supported"] for entry in entries),
        "n_unsupported": len(unsupported),
        "file_hashes": file_hashes,
        "cases": entries,
        "targets": targets,
        "groups": [
            {
                "target_variable": target,
                "observation_operator": operator,
                "operator_supported": _compact_operator(operator) in _SUPPORTED_OPERATORS,
                "case_ids": sorted(case_ids),
            }
            for (target, operator), case_ids in sorted(groups.items())
        ],
        "unsupported_operators": unsupported,
    }
