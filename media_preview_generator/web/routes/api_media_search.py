"""Media search API route: the Manual Generation typeahead."""

from typing import Any

from flask import jsonify, request

from ...search.all_servers import search_all_servers
from ..auth import api_token_required
from . import api
from ._helpers import limiter


@api.route("/media/search")
@api_token_required
@limiter.limit("20 per minute")
def media_search() -> Any:
    """Search enabled media servers for shows, movies, clips and episodes.

    Query params:
        q: search string (min 2 chars).
        server_id: optional: search only this server, the one the Manual Generation dialog publishes to. Omitted or
            blank searches every enabled server.

    Returns JSON ``{"query", "results", "error"}``; ``search.all_servers.search_all_servers`` describes a result.
    """
    from ..settings_manager import get_settings_manager

    query = (request.args.get("q") or "").strip()
    if len(query) < 2:
        return jsonify({"query": query, "results": [], "error": "Query must be at least 2 characters"}), 400

    server_id = (request.args.get("server_id") or "").strip()
    results = search_all_servers(get_settings_manager().get("media_servers"), query, server_id)
    return jsonify({"query": query, "results": results, "error": None})
