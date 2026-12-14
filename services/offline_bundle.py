"""Assemble user-uploaded files into an isolated in-memory application bundle."""

from __future__ import annotations

import hashlib
from typing import Any

import pandas as pd

from services.offline_data import OfflineDataBundle
from services.offline_data import use_offline_bundle
from services.offline_inputs import (
    load_uploaded_frames,
    normalize_hvc_variations,
    normalize_oos_history,
    normalize_reference_frame,
    normalize_transaction_frame,
)


_REFERENCE_INPUTS = {
    "commercial_referentiel": "offline_ref_commercial",
    "cds_referentiel": "offline_ref_cds",
    "pr_referentiel": "offline_ref_pr",
    "exclusions": "offline_ref_exclusions",
    "hvc_commercial_mapping": "offline_ref_hvc_commercial",
    "hvc_cds_assignments": "offline_ref_hvc_cds",
    "pr_pos_mapping": "offline_ref_pr_pos",
}


def _reference(files: Any, state_key: str, kind: str) -> pd.DataFrame:
    return load_uploaded_frames(
        files,
        state_key,
        transform=lambda frame: normalize_reference_frame(frame, kind),
    )


def build_offline_bundle(
    transactions: dict[str, Any],
    references: dict[str, Any],
    oos_snapshots: Any = None,
    fallback_snapshot_date: str | None = None,
    hvc_variations: Any = None,
    fallback_variation_timestamp: str | None = None,
) -> OfflineDataBundle:
    def identities(value: Any) -> list[tuple[str, int, str]]:
        if value is None:
            return []
        if isinstance(value, dict):
            return [identity for key in sorted(value) for identity in identities(value[key])]
        if isinstance(value, (list, tuple)):
            return [identity for item in value for identity in identities(item)]
        if hasattr(value, "name"):
            return [(
                str(value.name),
                int(getattr(value, "size", 0)),
                str(getattr(value, "file_id", "")),
            )]
        return []

    upload_identities = identities(transactions) + identities(references) + identities(oos_snapshots) + identities(hvc_variations)
    signature = hashlib.sha256(repr(upload_identities).encode("utf-8")).hexdigest()

    normalized_transactions = {
        segment: load_uploaded_frames(
            files,
            f"offline_tx_{segment}",
            transform=normalize_transaction_frame,
        )
        for segment, files in transactions.items()
    }

    tables = {
        name: _reference(references.get(name), state_key, name)
        for name, state_key in _REFERENCE_INPUTS.items()
        if name != "exclusions"
    }
    exclusion_sources = references.get("exclusions_by_category")
    if isinstance(exclusion_sources, dict):
        exclusion_frames = []
        for category, files in exclusion_sources.items():
            key = f"offline_ref_exclusions_{category}"
            frame = _reference(files, key, "exclusions")
            frame["category"] = category
            exclusion_frames.append(frame)
        tables["exclusions"] = (
            pd.concat(exclusion_frames, ignore_index=True)
            if exclusion_frames else normalize_reference_frame(pd.DataFrame(), "exclusions")
        )
    else:
        tables["exclusions"] = _reference(references.get("exclusions"), "offline_ref_exclusions", "exclusions")

    master_ii = _reference(
        references.get("pos_master_ii"), "offline_ref_pos_master_ii", "pos_referentiel"
    )
    master_iii = _reference(
        references.get("pos_master_iii"), "offline_ref_pos_master_iii", "pos_referentiel"
    )
    if master_ii["zone_centre"].isna().all():
        master_ii["zone_centre"] = "Centre II"
    if master_iii["zone_centre"].isna().all():
        master_iii["zone_centre"] = "Centre III"
    tables["pos_referentiel"] = pd.concat([master_ii, master_iii], ignore_index=True)
    pos_targets = _reference(references.get("pos_targets"), "offline_ref_pos_targets", "pos_targets")
    if not pos_targets.empty and "msisdn" in pos_targets.columns:
        target_map = pos_targets.rename(columns={"msisdn": "agent_msisdn"}).drop_duplicates("agent_msisdn")
        tables["pos_referentiel"] = tables["pos_referentiel"].drop(
            columns=[column for column in ("oos_target", "day_target") if column in tables["pos_referentiel"].columns]
        ).merge(target_map, on="agent_msisdn", how="left")
    tables["oos_history"] = load_uploaded_frames(
        oos_snapshots,
        "offline_oos_snapshots",
        transform=lambda frame: normalize_oos_history(frame, fallback_snapshot_date),
        cache_variant=fallback_snapshot_date,
    )
    tables["hvc_variations"] = load_uploaded_frames(
        hvc_variations,
        "offline_hvc_variations",
        transform=lambda frame: normalize_hvc_variations(frame, fallback_variation_timestamp),
        cache_variant=fallback_variation_timestamp,
    )

    bundle = OfflineDataBundle(
        transactions=normalized_transactions,
        tables=tables,
        signature=signature,
    )
    commercial_mapping = tables.get("hvc_commercial_mapping", pd.DataFrame())
    if not commercial_mapping.empty and commercial_mapping["ccial_msisdn"].isna().all():
        try:
            from controllers.performance_controller import normalize_commercial_mapping

            with use_offline_bundle(bundle):
                normalized_mapping = normalize_commercial_mapping(commercial_mapping)
            if not normalized_mapping.empty:
                bundle.tables["hvc_commercial_mapping"] = normalized_mapping.rename(columns={
                    "To_clean": "hvc_msisdn",
                    "Commercial_MSISDN": "ccial_msisdn",
                    "Commercial": "ccial_en_charge",
                })[["hvc_msisdn", "ccial_msisdn", "ccial_en_charge"]]
        except Exception:
            pass
    return bundle


def missing_performance_inputs(bundle: OfflineDataBundle, segment: str) -> list[str]:
    required_by_segment = {
        "commercial": [
            ("transactions", segment),
            ("tables", "commercial_referentiel"),
            ("tables", "pos_referentiel"),
            ("tables", "exclusions"),
            ("tables", "hvc_commercial_mapping"),
        ],
        "cds": [
            ("transactions", segment),
            ("tables", "cds_referentiel"),
            ("tables", "pos_referentiel"),
            ("tables", "exclusions"),
            ("tables", "hvc_cds_assignments"),
        ],
        "pr_caisse": [
            ("transactions", segment),
            ("tables", "pr_referentiel"),
            ("tables", "pos_referentiel"),
            ("tables", "exclusions"),
            ("tables", "pr_pos_mapping"),
        ],
    }
    labels = {
        "transactions": "transactions du segment",
        "commercial_referentiel": "référentiel commerciaux",
        "cds_referentiel": "référentiel CDS",
        "pr_referentiel": "référentiel PR/Caisses",
        "pos_referentiel": "maîtres POS Centre II et Centre III",
        "exclusions": "référentiel des comptes internes avec catégorie",
        "hvc_commercial_mapping": "mapping HVC ↔ commerciaux",
        "hvc_cds_assignments": "affectation HVC ↔ CDS",
        "pr_pos_mapping": "mapping Point Relais ↔ POS",
    }
    missing = []
    for group, key in required_by_segment[segment]:
        frame = bundle.transactions.get(key) if group == "transactions" else bundle.tables.get(key)
        if frame is None or frame.empty:
            missing.append(labels.get(key, key))
    return missing
