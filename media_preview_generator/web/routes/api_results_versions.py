"""Older results: what each feature would redo, and the Redo and Keep choices."""

from __future__ import annotations

from dataclasses import asdict

from flask import jsonify

from ...results_versions import actions
from ...results_versions.registry import FEATURES
from ...results_versions.report import build_reports
from ..auth import api_token_required
from . import api
from ._helpers import read_json_object, require_writable_config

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

    Body (optional, ``intro_credits`` only): ``{"server_id", "library_id"}`` to redo one library.

    Returns:
        202 with ``{"job_ids": [...]}``, 400 when the feature is turned off on every server or the library can't be
        redone, 404 for an unknown feature.
    """
    if feature not in FEATURES:
        return jsonify({"error": "Unknown feature"}), 404
    data = read_json_object(may_be_empty=True)
    if "server_id" in data or "library_id" in data:
        return _redo_library(feature, data.get("server_id"), data.get("library_id"))
    try:
        job_ids = actions.redo(feature)
    except ValueError:
        return jsonify(
            {"error": f"Couldn't start the redo: {FEATURES[feature].label} is turned off on every server."}
        ), 400
    return jsonify({"job_ids": job_ids}), 202


def _redo_library(feature: str, server_id: object, library_id: object):
    if feature != "intro_credits":
        return jsonify({"error": "Couldn't start the redo: only Intro & Credits can redo one library."}), 400
    if not isinstance(server_id, str) or not server_id or not isinstance(library_id, str) or not library_id:
        return jsonify({"error": "Couldn't start the redo: server_id and library_id must both be given as text."}), 400
    try:
        job_ids = actions.redo_library(server_id, library_id)
    except ValueError as exc:
        return jsonify({"error": f"Couldn't start the redo: {exc}"}), 400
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
