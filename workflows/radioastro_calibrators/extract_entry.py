from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import numpy as np

try:
    from .field_match import position_problem
    from .flux_weblog import build_estimate, load_flux_models, write_flux_estimate
except ImportError:  # Direct execution by CASA: ``casa -c extract_entry.py ...``
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from field_match import position_problem
    from flux_weblog import build_estimate, load_flux_models, write_flux_estimate


BAND_RANGES_HZ = {
    "L": (1e9, 2e9),
    "S": (2e9, 4e9),
    "C": (4e9, 8e9),
    "X": (8e9, 12e9),
    "KU": (12e9, 18e9),
    "K": (18e9, 26.5e9),
    "KA": (26.5e9, 40e9),
    "Q": (40e9, 50e9),
}
MIN_BANDWIDTH_HZ = 10e6


def find_first_ms(root):
    candidates = [
        path for path in Path(root).rglob("*.ms")
        if path.is_dir() and (path / "table.dat").is_file()
    ]
    return sorted(candidates)[0] if candidates else None


def _read_table(table_factory, path, callback):
    table = table_factory()
    table.open(str(path))
    try:
        return callback(table)
    finally:
        table.close()


def require_corrected_data(ms_path, table_factory):
    columns = _read_table(table_factory, ms_path, lambda table: set(table.colnames()))
    if "CORRECTED_DATA" not in columns:
        raise ValueError("MeasurementSet does not contain CORRECTED_DATA")


def require_field(ms_path, field_name, table_factory):
    """Return the FIELD ids named ``field_name`` (the gain calibrator)."""
    names = _read_table(table_factory, Path(ms_path) / "FIELD", lambda table: table.getcol("NAME"))
    field_ids = [index for index, name in enumerate(names) if str(name) == field_name]
    if not field_ids:
        raise ValueError("Field %r is not present in the MeasurementSet" % field_name)
    return field_ids


def require_field_position(ms_path, field_ids, ra, dec, table_factory):
    """Fail unless every FIELD row named for the gain calibrator lies at the requested source's
    catalog position; returns the field position in degrees (from PHASE_DIR)."""
    phase_dir = _read_table(table_factory, Path(ms_path) / "FIELD",
                            lambda table: np.asarray(table.getcol("PHASE_DIR"), dtype=float))
    positions = []
    for field_id in field_ids:
        ra_rad, dec_rad = phase_dir[0, 0, field_id], phase_dir[1, 0, field_id]
        positions.append((float(np.degrees(ra_rad)) % 360.0, float(np.degrees(dec_rad))))
    for field_ra, field_dec in positions:
        problem = position_problem(field_ra, field_dec, ra, dec)
        if problem:
            raise ValueError("Field is not the requested source: %s" % problem)
    return positions[0]


def _has_unflagged_data(ms_path, table_factory, rows, chunk_rows=20000):
    """True when any FLAG sample of the given main-table rows is unflagged (FLAG_ROW rows count as flagged).

    Reads FLAG in chunks of the selected rows and stops at the first unflagged sample, so a usable SPW
    costs one chunk; only a fully flagged SPW is read completely.
    """
    table = table_factory()
    table.open(str(ms_path))
    try:
        has_flag_row = "FLAG_ROW" in table.colnames()
        selection = table.selectrows([int(row) for row in rows])
        try:
            for start in range(0, len(rows), chunk_rows):
                count = min(chunk_rows, len(rows) - start)
                flags = np.asarray(selection.getcol("FLAG", startrow=start, nrow=count), dtype=bool)
                usable_rows = np.ones(flags.shape[-1], dtype=bool)
                if has_flag_row:
                    usable_rows = ~np.asarray(selection.getcol("FLAG_ROW", startrow=start, nrow=count), dtype=bool)
                if np.any(~flags[..., usable_rows]):
                    return True
            return False
        finally:
            selection.close()
    finally:
        table.close()


def select_spw(ms_path, band_guess, table_factory, field_ids, flux_models=None, field_name=None):
    """Pick the SPW to extract for the gain calibrator.

    Candidates are SPWs with rows for the field and at least MIN_BANDWIDTH_HZ. They are ranked by
    (pipeline flux model covers the SPW, SPW in ``band_guess``, bandwidth) and the first one with any
    unflagged sample for the field is chosen: the pipeline flags whole SPWs (RFI, failed calibration)
    and applies no flux model to them, so such an SPW is unusable. ``flux_models`` is the
    (models, fits) pair from load_flux_models; None ranks every SPW as uncovered. Flags are kept in the
    split MS. The returned dict has ``selection``: every candidate considered, for provenance.
    """
    def read_spws(table):
        result = []
        for spw in range(table.nrows()):
            frequencies = np.asarray(table.getcell("CHAN_FREQ", spw), dtype=float)
            if frequencies.size:
                result.append(
                    {
                        "spw": spw,
                        "f_center_hz": float(np.median(frequencies)),
                        "bandwidth_hz": float(np.max(frequencies) - np.min(frequencies)),
                    }
                )
        return result

    spws = _read_table(table_factory, Path(ms_path) / "SPECTRAL_WINDOW", read_spws)
    if not spws:
        raise ValueError("MeasurementSet has no readable spectral windows")
    # Only small integer columns are read: loading FLAG for a whole MS takes several GB.
    data_desc_ids, row_fields = _read_table(
        table_factory,
        ms_path,
        lambda table: (np.asarray(table.getcol("DATA_DESC_ID")), np.asarray(table.getcol("FIELD_ID"))),
    )
    dd_to_spw = _read_table(
        table_factory,
        Path(ms_path) / "DATA_DESCRIPTION",
        lambda table: np.asarray(table.getcol("SPECTRAL_WINDOW_ID"), dtype=int),
    )
    field_rows = np.isin(row_fields, field_ids)
    field_ddids = np.unique(data_desc_ids[field_rows])
    field_spws = set(int(spw) for spw in dd_to_spw[field_ddids])
    band = str(band_guess or "").strip().upper()
    band_range = BAND_RANGES_HZ.get(band)
    for info in spws:
        info["matches_band"] = bool(
            band_range and band_range[0] <= info["f_center_hz"] <= band_range[1]
        )

    observed = [info for info in spws if info["spw"] in field_spws]
    if not observed:
        raise ValueError("No spectral window has rows for the gain calibrator")
    wide = [info for info in observed if info["bandwidth_hz"] >= MIN_BANDWIDTH_HZ]
    if not wide:
        best = max(observed, key=lambda info: info["bandwidth_hz"])
        raise ValueError(
            "SPW %s bandwidth %.3f MHz is below %.3f MHz"
            % (best["spw"], best["bandwidth_hz"] / 1e6, MIN_BANDWIDTH_HZ / 1e6)
        )
    for info in wide:
        info["flux_status"] = None
        if flux_models is not None:
            info["flux_status"] = build_estimate(
                flux_models[0], flux_models[1], field_name, selected_spw=info["spw"],
                spw_center_ghz=info["f_center_hz"] / 1e9,
            )["status"]
    ranked = sorted(wide, key=lambda info: (info["flux_status"] == "available", info["matches_band"],
                                            info["bandwidth_hz"], -info["spw"]), reverse=True)
    selection = []
    for info in ranked:
        ddids = [dd for dd in field_ddids if int(dd_to_spw[dd]) == info["spw"]]
        rows = np.flatnonzero(field_rows & np.isin(data_desc_ids, ddids))
        info["has_unflagged_data"] = _has_unflagged_data(ms_path, table_factory, rows)
        selection.append({key: info[key] for key in
                          ("spw", "f_center_hz", "bandwidth_hz", "matches_band", "flux_status", "has_unflagged_data")})
        if info["has_unflagged_data"]:
            return dict(info, selection=selection)
    raise ValueError("Every spectral window of the gain calibrator is fully flagged: %s"
                     % ", ".join(str(info["spw"]) for info in ranked))


def extract_entry(entry, download_root, output_root, table_factory, split_task, listobs_task):
    entry_id = str(entry.get("entry_id") or "").strip()
    field = str(entry.get("gain_calibrator_name") or "").strip()
    if not entry_id or not field:
        raise ValueError("entry_id and gain_calibrator_name are required")
    source_ms = find_first_ms(download_root)
    if source_ms is None:
        raise FileNotFoundError("No downloaded MeasurementSet found under %s" % download_root)
    require_corrected_data(source_ms, table_factory)
    field_ids = require_field(source_ms, field, table_factory)
    field_ra, field_dec = require_field_position(source_ms, field_ids, entry.get("ra"), entry.get("dec"), table_factory)
    flux_models = load_flux_models(download_root, field)
    spw = select_spw(source_ms, entry.get("band_guess"), table_factory, field_ids,
                     flux_models=flux_models, field_name=field)

    output_dir = Path(output_root) / entry_id
    output_dir.mkdir(parents=True, exist_ok=True)
    output_ms = output_dir / (entry_id + ".ms")
    if output_ms.exists():
        shutil.rmtree(output_ms)
    split_task(
        vis=str(source_ms),
        outputvis=str(output_ms),
        field=field,
        spw=str(spw["spw"]),
        datacolumn="corrected",
        keepflags=True,
    )
    if not output_ms.is_dir():
        raise RuntimeError("CASA split did not create %s" % output_ms)
    listobs_path = output_dir / "listobs.txt"
    listobs_task(vis=str(output_ms), listfile=str(listobs_path), overwrite=True)

    flux = build_estimate(flux_models[0], flux_models[1], field, selected_spw=spw["spw"],
                          spw_center_ghz=spw["f_center_hz"] / 1e9, band=entry.get("band_guess"))
    flux_path = output_dir / "flux_estimate.json"
    write_flux_estimate(flux, flux_path)
    metadata = {
        "entry_id": entry_id,
        "source_ms": str(source_ms),
        "extracted_ms": str(output_ms),
        "gain_calibrator_name": field,
        "calibrator_id": entry.get("calibrator_id"),
        "field_ra_deg": field_ra,
        "field_dec_deg": field_dec,
        "requested_ra": entry.get("ra"),
        "requested_dec": entry.get("dec"),
        "selected_spw": str(spw["spw"]),
        "spw_center_ghz": spw["f_center_hz"] / 1e9,
        "spw_bandwidth_mhz": spw["bandwidth_hz"] / 1e6,
        "spw_matches_band": spw["matches_band"],
        "spw_selection": spw["selection"],
        "listobs": str(listobs_path),
        "flux_estimate": str(flux_path),
    }
    metadata_path = output_dir / "extraction_metadata.json"
    metadata_path.write_text(json.dumps(metadata, indent=2) + "\n")
    return metadata


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--entry-json", required=True)
    parser.add_argument("--download-root", required=True)
    parser.add_argument("--output-root", required=True)
    parser.add_argument("--result-json", required=True)
    args = parser.parse_args(argv)
    from casatasks import listobs, split
    from casatools import table

    entry = json.loads(Path(args.entry_json).read_text())
    result = extract_entry(entry, args.download_root, args.output_root, table, split, listobs)
    Path(args.result_json).write_text(json.dumps(result, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
