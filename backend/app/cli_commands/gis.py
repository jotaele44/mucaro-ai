"""`mucaro` commands: GIS corpus, layers, projections and map exports.

Moved verbatim from backend/app/cli.py, which re-exports every name here. Names tests patch on cli are read as _cli.<name>."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from ..cli import (
    emit_error,
    emit_payload,
)
from ..config import Settings
from ..gis_corpus import validate_real_gis_corpus
from ..gis_crs import reproject_geojson_crs
from ..gis_export import create_map_export_manifest
from ..gis_geodesy import measure_geojson_ellipsoidal
from ..gis_hydrology import condition_raster_depressions, derive_raster_d8_flow
from ..gis_processing import (
    GISProcessingError,
    clip_geojson_by_bbox,
    compare_geojson_geometries,
    convert_csv_points_to_geojson,
    filter_geojson_by_bbox,
    inspect_geojson,
    measure_geojson,
    overlay_geojson_collections,
    reproject_geojson,
    spatial_join_points_to_polygons,
)
from ..gis_raster import (
    clip_raster_bbox,
    derive_raster_hillshade,
    derive_raster_terrain,
    inspect_raster,
    resample_raster,
    sample_raster,
)
from ..gis_render import validate_rendered_map
from ..gis_topology_repair import repair_geojson_topology
from ..gis_vector_formats import inspect_vector_format
from ..gis_vector_raster import analyze_vector_raster_intersection, compute_zonal_statistics


def run_gis_inspect(args: argparse.Namespace, cfg: Settings) -> int:
    path = Path(args.geojson_path)
    if not path.is_absolute():
        path = cfg.project_root / path
    try:
        result = inspect_geojson(path, cfg=cfg)
    except GISProcessingError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0 if not str(result.get("status", "")).startswith("ERROR_") else 2


def run_gis_point_in_polygon(args: argparse.Namespace, cfg: Settings) -> int:
    points_path = Path(args.points_path)
    polygons_path = Path(args.polygons_path)
    if not points_path.is_absolute():
        points_path = cfg.project_root / points_path
    if not polygons_path.is_absolute():
        polygons_path = cfg.project_root / polygons_path
    try:
        result = spatial_join_points_to_polygons(
            points_path,
            polygons_path,
            cfg=cfg,
            require_matching_crs=not args.allow_crs_mismatch,
        )
    except GISProcessingError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0 if not str(result.get("status", "")).startswith("ERROR_") else 2


def run_gis_compare(args: argparse.Namespace, cfg: Settings) -> int:
    left_path = Path(args.left_path)
    right_path = Path(args.right_path)
    if not left_path.is_absolute():
        left_path = cfg.project_root / left_path
    if not right_path.is_absolute():
        right_path = cfg.project_root / right_path
    try:
        result = compare_geojson_geometries(left_path, right_path, cfg=cfg, match_on=args.match_on)
    except GISProcessingError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0 if not str(result.get("status", "")).startswith("ERROR_") else 2


def run_gis_overlay(args: argparse.Namespace, cfg: Settings) -> int:
    left_path = Path(args.left_path)
    right_path = Path(args.right_path)
    if not left_path.is_absolute():
        left_path = cfg.project_root / left_path
    if not right_path.is_absolute():
        right_path = cfg.project_root / right_path
    try:
        result = overlay_geojson_collections(
            left_path,
            right_path,
            cfg=cfg,
            operation=args.overlay_operation,
            match_on=args.match_on,
        )
    except GISProcessingError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0 if not str(result.get("status", "")).startswith("ERROR_") else 2


def run_gis_reproject(args: argparse.Namespace, cfg: Settings) -> int:
    path = Path(args.geojson_path)
    if not path.is_absolute():
        path = cfg.project_root / path
    try:
        result = reproject_geojson(path, target_crs=args.target_crs, cfg=cfg, source_crs=args.source_crs)
    except GISProcessingError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0 if not str(result.get("status", "")).startswith("ERROR_") else 2


def run_gis_csv_points(args: argparse.Namespace, cfg: Settings) -> int:
    path = Path(args.csv_path)
    if not path.is_absolute():
        path = cfg.project_root / path
    try:
        result = convert_csv_points_to_geojson(
            path,
            latitude_column=args.lat_column,
            longitude_column=args.lon_column,
            cfg=cfg,
            id_column=args.id_column,
            crs=args.crs,
            delimiter=args.delimiter,
            skip_invalid_rows=args.skip_invalid_rows,
        )
    except GISProcessingError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0 if not str(result.get("status", "")).startswith("ERROR_") else 2


def run_gis_filter_bbox(args: argparse.Namespace, cfg: Settings) -> int:
    path = Path(args.geojson_path)
    if not path.is_absolute():
        path = cfg.project_root / path
    try:
        result = filter_geojson_by_bbox(
            path,
            min_x=args.min_x,
            min_y=args.min_y,
            max_x=args.max_x,
            max_y=args.max_y,
            cfg=cfg,
            mode=args.mode,
        )
    except GISProcessingError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0 if not str(result.get("status", "")).startswith("ERROR_") else 2


def run_gis_clip_bbox(args: argparse.Namespace, cfg: Settings) -> int:
    path = Path(args.geojson_path)
    if not path.is_absolute():
        path = cfg.project_root / path
    try:
        result = clip_geojson_by_bbox(
            path,
            min_x=args.min_x,
            min_y=args.min_y,
            max_x=args.max_x,
            max_y=args.max_y,
            cfg=cfg,
        )
    except GISProcessingError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0 if not str(result.get("status", "")).startswith("ERROR_") else 2


def run_gis_measure(args: argparse.Namespace, cfg: Settings) -> int:
    path = Path(args.geojson_path)
    if not path.is_absolute():
        path = cfg.project_root / path
    try:
        result = measure_geojson(
            path,
            cfg=cfg,
            coordinate_units=args.coordinate_units,
            measurement_mode=args.measurement_mode,
        )
    except GISProcessingError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0 if not str(result.get("status", "")).startswith("ERROR_") else 2


def _resolve_project_path(value: str, cfg: Settings) -> Path:
    path = Path(value)
    return path if path.is_absolute() else cfg.project_root / path


def _run_gis_report(args: argparse.Namespace, operation: Any) -> int:
    try:
        result = operation()
    except GISProcessingError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0 if not str(result.get("status", "")).startswith("ERROR_") else 2


def run_gis_reproject_crs(args: argparse.Namespace, cfg: Settings) -> int:
    path = _resolve_project_path(args.geojson_path, cfg)
    return _run_gis_report(
        args,
        lambda: reproject_geojson_crs(path, target_crs=args.target_crs, cfg=cfg, source_crs=args.source_crs),
    )


def run_gis_repair_topology(args: argparse.Namespace, cfg: Settings) -> int:
    path = _resolve_project_path(args.geojson_path, cfg)
    return _run_gis_report(args, lambda: repair_geojson_topology(path, cfg=cfg))


def run_gis_measure_ellipsoidal(args: argparse.Namespace, cfg: Settings) -> int:
    path = _resolve_project_path(args.geojson_path, cfg)
    return _run_gis_report(args, lambda: measure_geojson_ellipsoidal(path, cfg=cfg))


def run_gis_inspect_vector(args: argparse.Namespace, cfg: Settings) -> int:
    path = _resolve_project_path(args.vector_path, cfg)
    return _run_gis_report(args, lambda: inspect_vector_format(path, cfg=cfg))


def run_gis_inspect_raster(args: argparse.Namespace, cfg: Settings) -> int:
    path = _resolve_project_path(args.raster_path, cfg)
    return _run_gis_report(args, lambda: inspect_raster(path, cfg=cfg))


def run_gis_sample_raster(args: argparse.Namespace, cfg: Settings) -> int:
    path = _resolve_project_path(args.raster_path, cfg)
    points = [(float(point[0]), float(point[1])) for point in args.point]
    return _run_gis_report(args, lambda: sample_raster(path, points, cfg=cfg))


def run_gis_clip_raster(args: argparse.Namespace, cfg: Settings) -> int:
    path = _resolve_project_path(args.raster_path, cfg)
    bbox = (args.min_x, args.min_y, args.max_x, args.max_y)
    return _run_gis_report(args, lambda: clip_raster_bbox(path, bbox, cfg=cfg))


def run_gis_vector_raster(args: argparse.Namespace, cfg: Settings) -> int:
    vector_path = _resolve_project_path(args.vector_path, cfg)
    raster_path = _resolve_project_path(args.raster_path, cfg)
    return _run_gis_report(
        args,
        lambda: analyze_vector_raster_intersection(vector_path, raster_path, cfg=cfg, band=args.band, inclusion_rule=args.inclusion_rule),
    )


def run_gis_zonal_stats(args: argparse.Namespace, cfg: Settings) -> int:
    vector_path = _resolve_project_path(args.vector_path, cfg)
    raster_path = _resolve_project_path(args.raster_path, cfg)
    return _run_gis_report(
        args,
        lambda: compute_zonal_statistics(vector_path, raster_path, cfg=cfg, band=args.band, inclusion_rule=args.inclusion_rule),
    )


def run_gis_resample_raster(args: argparse.Namespace, cfg: Settings) -> int:
    path = _resolve_project_path(args.raster_path, cfg)
    return _run_gis_report(
        args,
        lambda: resample_raster(path, width=args.width, height=args.height, method=args.method, cfg=cfg),
    )


def run_gis_derive_terrain(args: argparse.Namespace, cfg: Settings) -> int:
    path = _resolve_project_path(args.raster_path, cfg)
    return _run_gis_report(
        args,
        lambda: derive_raster_terrain(
            path,
            band=args.band,
            elevation_units=args.elevation_units,
            cfg=cfg,
        ),
    )


def run_gis_derive_hillshade(args: argparse.Namespace, cfg: Settings) -> int:
    path = _resolve_project_path(args.raster_path, cfg)
    return _run_gis_report(
        args,
        lambda: derive_raster_hillshade(
            path,
            band=args.band,
            elevation_units=args.elevation_units,
            azimuth_degrees=args.azimuth,
            altitude_degrees=args.altitude,
            cfg=cfg,
        ),
    )


def run_gis_condition_depressions(args: argparse.Namespace, cfg: Settings) -> int:
    path = _resolve_project_path(args.raster_path, cfg)
    return _run_gis_report(
        args,
        lambda: condition_raster_depressions(
            path,
            band=args.band,
            elevation_units=args.elevation_units,
            maximum_fill_depth_m=args.maximum_fill_depth_m,
            cfg=cfg,
        ),
    )


def run_gis_derive_d8_flow(args: argparse.Namespace, cfg: Settings) -> int:
    path = _resolve_project_path(args.raster_path, cfg)
    return _run_gis_report(
        args,
        lambda: derive_raster_d8_flow(
            path,
            band=args.band,
            elevation_units=args.elevation_units,
            elevation_tolerance_m=args.elevation_tolerance_m,
            gradient_tie_tolerance=args.gradient_tie_tolerance,
            cfg=cfg,
        ),
    )


def run_gis_validate_corpus(args: argparse.Namespace, cfg: Settings) -> int:
    path = _resolve_project_path(args.manifest_path, cfg)
    return _run_gis_report(args, lambda: validate_real_gis_corpus(path, cfg=cfg))


def run_gis_map_export_manifest(args: argparse.Namespace, cfg: Settings) -> int:
    output_path = _resolve_project_path(args.output_path, cfg)
    layers = [
        {
            "path": str(_resolve_project_path(path_value, cfg)),
            "crs": crs,
            "name": Path(path_value).name,
            "role": "source",
        }
        for path_value, crs in args.layer
    ]
    return _run_gis_report(
        args,
        lambda: create_map_export_manifest(
            cfg=cfg,
            output_path=output_path,
            layers=layers,
            extent=list(args.extent),
            output_crs=args.output_crs,
            renderer=args.renderer,
            renderer_version=args.renderer_version,
        ),
    )


def run_gis_map_render_validate(args: argparse.Namespace, cfg: Settings) -> int:
    output_path = _resolve_project_path(args.output_path, cfg)
    manifest_path = _resolve_project_path(args.manifest, cfg) if args.manifest else None
    return _run_gis_report(
        args,
        lambda: validate_rendered_map(
            cfg=cfg,
            output_path=output_path,
            manifest_path=manifest_path,
            min_width=args.min_width,
            min_height=args.min_height,
            max_pixels=args.max_pixels,
        ),
    )
