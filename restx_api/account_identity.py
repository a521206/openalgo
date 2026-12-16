"""Authenticated OpenAlgo brokerage-account identity API."""

from flask import jsonify, request
from flask_restx import Namespace, Resource
from marshmallow import ValidationError

from database.auth_db import get_session_account_identity

from .account_schema import FundsSchema

api = Namespace("account", description="Authenticated account identity")
account_schema = FundsSchema()


@api.route("/", strict_slashes=False)
class AccountIdentity(Resource):
    def post(self):
        try:
            api_key = account_schema.load(request.json)["apikey"]
        except ValidationError as err:
            return jsonify({"status": "error", "message": err.messages}), 400
        account_id, broker = get_session_account_identity(api_key)
        if not account_id or not broker:
            return jsonify({"status": "error", "message": "Authenticated broker account identity is unavailable"}), 409
        return jsonify({"status": "success", "data": {"account_id": account_id, "broker": broker}}), 200
