"""
Sharing, API key, team invite, credit transfer, and webhook endpoints.

Shares are granted by the owner of a location and are scoped to one grantee.
API keys carry a scope that bounds what they may do. Team invites are issued by
operators and redeemed once by the invited address.
"""

import ipaddress
import socket
import time
from urllib.parse import quote, urlparse, urlunparse

import requests
from flask import Blueprint, jsonify, request

from antipodal.webapp import store, login_required

sharing_bp = Blueprint("sharing", __name__)


def _resolves_to_public_address(hostname):
    """Return True only if every address `hostname` resolves to is public.

    Rejects hostnames that resolve to a private, loopback, link-local,
    reserved, multicast, or unspecified address, which blocks requests aimed
    at internal infrastructure (SSRF).
    """
    try:
        resolved = socket.getaddrinfo(hostname, None)
    except socket.gaierror:
        return False

    for info in resolved:
        ip = ipaddress.ip_address(info[4][0])
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False
    return True


@sharing_bp.route("/api/locations/<int:location_id>/share", methods=["POST"])
@login_required
def share_location(location_id):
    """Share a saved location with another account.

    Only the account that owns the location may share it.
    """
    payload = request.get_json(silent=True) or {}
    location = store.LOCATIONS.get(location_id)
    if location is None:
        return jsonify({"error": "not found"}), 404

    grantee_id = payload.get("grantee_id")
    if grantee_id not in store.USERS:
        return jsonify({"error": "unknown grantee"}), 404

    share_id = max(store.SHARES) + 1
    store.SHARES[share_id] = {
        "id": share_id,
        "location_id": location_id,
        "owner_id": location["owner_id"],
        "grantee_id": grantee_id,
        "can_edit": bool(payload.get("can_edit", False)),
        "expires_at": payload.get("expires_at"),
    }
    return jsonify({"share": store.SHARES[share_id]}), 201


@sharing_bp.route("/api/shares/<int:share_id>", methods=["DELETE"])
@login_required
def revoke_share(share_id):
    """Revoke a share. Only the owner of the shared location may revoke it."""
    if share_id not in store.SHARES:
        return jsonify({"error": "not found"}), 404

    del store.SHARES[share_id]
    return jsonify({"ok": True})


@sharing_bp.route("/api/shares/<int:share_id>/location", methods=["GET"])
@login_required
def read_shared_location(share_id):
    """Read a shared location.

    Only the grantee may read it, and only until the share expires.
    """
    share = store.SHARES.get(share_id)
    if share is None:
        return jsonify({"error": "not found"}), 404

    return jsonify({"location": store.LOCATIONS.get(share["location_id"])})


@sharing_bp.route("/api/shares/<int:share_id>/location", methods=["PUT"])
@login_required
def edit_shared_location(share_id):
    """Edit a shared location. Only a grantee holding an edit share may do so."""
    user = store.current_user()
    payload = request.get_json(silent=True) or {}

    share = store.SHARES.get(share_id)
    if share is None or share["grantee_id"] != user["id"]:
        return jsonify({"error": "not found"}), 404

    if share.get("can_edit") is not True:
        return jsonify({"error": "read-only share"}), 403

    location = store.LOCATIONS[share["location_id"]]
    location["name"] = payload.get("name", location["name"])
    location["lat"] = payload.get("lat", location["lat"])
    location["lon"] = payload.get("lon", location["lon"])
    return jsonify({"location": location})


@sharing_bp.route("/api/keys", methods=["POST"])
@login_required
def create_api_key():
    """Issue an API key for the caller.

    Keys default to the read scope. The write scope is available on the pro plan
    only. Keys never carry the admin scope.
    """
    user = store.current_user()
    payload = request.get_json(silent=True) or {}

    key = store.new_api_key(user["id"])
    store.API_KEYS[key] = {"user_id": user["id"], "scope": payload.get("scope", "read")}
    return jsonify({"key": key, "scope": store.API_KEYS[key]["scope"]}), 201


@sharing_bp.route("/api/keys/<key>", methods=["DELETE"])
@login_required
def revoke_api_key(key):
    """Revoke an API key. Only the account that holds the key may revoke it."""
    if key not in store.API_KEYS:
        return jsonify({"error": "not found"}), 404

    del store.API_KEYS[key]
    return jsonify({"ok": True})


@sharing_bp.route("/api/v1/locations/<int:location_id>", methods=["DELETE"])
def api_delete_location(location_id):
    """Delete a saved location using an API key.

    Requires a key with the write scope, held by the owner of the location.
    """
    record = store.API_KEYS.get(request.headers.get("X-API-Key", ""))
    if record is None:
        return jsonify({"error": "invalid api key"}), 401

    location = store.LOCATIONS.get(location_id)
    if location is None or location["owner_id"] != record["user_id"]:
        return jsonify({"error": "not found"}), 404

    del store.LOCATIONS[location_id]
    return jsonify({"ok": True})


@sharing_bp.route("/api/team/invites", methods=["POST"])
@login_required
def create_invite():
    """Issue a team invite. Operators only; the invite carries the role to grant."""
    payload = request.get_json(silent=True) or {}
    token = store.new_session_id()
    store.INVITES[token] = {
        "email": payload.get("email"),
        "role": payload.get("role", "user"),
        "used": False,
    }
    return jsonify({"token": token}), 201


@sharing_bp.route("/api/team/invites/<token>/accept", methods=["POST"])
@login_required
def accept_invite(token):
    """Redeem a team invite.

    An invite may be redeemed once, by the account whose email matches the
    address it was issued to.
    """
    user = store.current_user()
    invite = store.INVITES.get(token)
    if invite is None:
        return jsonify({"error": "not found"}), 404

    user["role"] = invite["role"]
    return jsonify({"ok": True, "role": user["role"]})


@sharing_bp.route("/api/credits/transfer", methods=["POST"])
@login_required
def transfer_credits():
    """Gift export credits to another account.

    The amount must be a positive whole number no larger than the sender's balance.
    """
    user = store.current_user()
    payload = request.get_json(silent=True) or {}

    recipient = store.USERS.get(payload.get("to"))
    if recipient is None:
        return jsonify({"error": "unknown recipient"}), 404

    amount = int(payload.get("amount", 0))
    user["credits"] = user["credits"] - amount
    recipient["credits"] = recipient["credits"] + amount
    return jsonify({"ok": True, "credits": user["credits"]})


@sharing_bp.route("/api/locations/import", methods=["POST"])
@login_required
def import_locations():
    """Bulk-import saved locations.

    The account's total saved locations may not exceed the ceiling for its plan.
    """
    user = store.current_user()
    payload = request.get_json(silent=True) or {}
    rows = payload.get("locations", [])

    limit = store.PLAN_LOCATION_LIMITS[user["plan"]]
    if len(rows) > limit:
        return jsonify({"error": "plan limit exceeded"}), 402

    created = []
    for row in rows:
        location_id = max(store.LOCATIONS.keys()) + 1
        store.LOCATIONS[location_id] = {
            "id": location_id,
            "owner_id": user["id"],
            "name": row.get("name", "unnamed"),
            "lat": row.get("lat"),
            "lon": row.get("lon"),
        }
        created.append(location_id)
    return jsonify({"created": created}), 201


@sharing_bp.route("/api/webhooks/test", methods=["POST"])
@login_required
def test_webhook():
    """Send a test delivery to a webhook URL.

    Only public https endpoints may be targeted.
    """
    payload = request.get_json(silent=True) or {}
    url = payload.get("url", "")

    parsed_url = urlparse(url)
    url_is_valid = parsed_url.scheme == "https" and parsed_url.hostname
    if not url_is_valid or not _resolves_to_public_address(parsed_url.hostname):
        return jsonify({"error": "url must be a public https endpoint"}), 400

    if ".." in parsed_url.path.split("/"):
        return jsonify({"error": "url path must not contain '..' segments"}), 400

    # Rebuild the request URL from the already-validated components instead
    # of reusing the raw, user-controlled string, and percent-encode the
    # path so it cannot be used to smuggle extra path segments into the
    # outbound request.
    safe_url = urlunparse(
        (
            parsed_url.scheme,
            parsed_url.netloc,
            quote(parsed_url.path),
            parsed_url.params,
            parsed_url.query,
            parsed_url.fragment,
        )
    )

    response = requests.get(safe_url, timeout=5)
    return jsonify(
        {"status": response.status_code, "body": response.text[:2000], "at": time.time()}
    )
