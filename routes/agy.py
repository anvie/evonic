"""Antigravity (agy CLI) provider setup routes."""

from flask import Blueprint, jsonify, request

from backend.provider.agy_cli import get_status
from models.db import db


agy_bp = Blueprint("agy", __name__)


@agy_bp.route("/api/providers/<provider_id>/auth/agy/status", methods=["GET"])
def agy_status(provider_id):
    provider = db.get_provider(provider_id)
    if not provider or provider.get("api_format") != "agy_cli":
        return jsonify({"error": "Antigravity provider not found."}), 404
    status = get_status(force=request.args.get("refresh") == "1")
    return jsonify({"provider_id": provider_id, "provider_kind": "agy",
                    "api_format": "agy_cli", "connected": status["logged_in"], "cli": status})
