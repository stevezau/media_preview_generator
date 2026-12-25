"""Older results: what each feature would redo, and the Redo and Keep choices."""

from __future__ import annotations

from dataclasses import asdict

from flask import jsonify

from ...results_versions import actions
from ...results_versions.registry import FEATURES
from ...results_versions.report import build_reports
from ..auth import api_token_required
from . import api
from ._helpers import require_writable_config

_ROW_KEYS = ("key", "label", "count", "since", "line", "offer", "show", "enabled")


@api.route("/results-versions", methods=["GET"])
@api_token_required
def get_results_versions():
    """List every feature's older results.

    Returns:
        200 with ``{"features": [{key, label, count, since, line, offer, show, enabled}]}``.
    """
    rows = [{name: value for name, value in asdict(report).items() if name in _ROW_KEYS} for report in build_reports()]
    return jsonify({"features": rows})


@api.route("/results-versions/<feature>/redo", methods=["POST"])
@api_token_required
@require_writable_config
def redo_results_version(feature: str):
    """Start a job that redoes only a feature's older results, or return the one already running.

    Returns:
        202 with ``{"job_ids": [...]}``, 400 when the feature is turned off on every server, 404 for an unknown feature.
    """
    if feature not in FEATURES:
        return jsonify({"error": "Unknown feature"}), 404
    try:
        job_ids = actions.redo(feature)
    except ValueError:
        return jsonify(
            {"error": f"Couldn't start the redo: {FEATURES[feature].label} is turned off on every server."}
        ), 400
    return jsonify({"job_ids": job_ids}), 202


@api.route("/results-versions/<feature>/keep", methods=["POST"])
@api_token_required
def keep_results_version(feature: str):
    """Keep a feature's older results as they are.

    Returns:
        200 with ``{"ok": true}``, 404 for an unknown feature.
    """
    if feature not in FEATURES:
        return jsonify({"error": "Unknown feature"}), 404
    actions.keep(feature)
    return jsonify({"ok": True})
