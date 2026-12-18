import os

from flask import jsonify, make_response, request
from flask_restx import Namespace, Resource
from marshmallow import ValidationError

from limiter import limiter
from services.strategy_positions_service import get_strategy_positions
from utils.logging import get_logger

from .account_schema import StrategyPositionsSchema

API_RATE_LIMIT = os.getenv("API_RATE_LIMIT", "10 per second")
api = Namespace("strategypositions", description="Strategy-owned Positions API")
logger = get_logger(__name__)
schema = StrategyPositionsSchema()


@api.route("/", strict_slashes=False)
class StrategyPositions(Resource):
    @limiter.limit(API_RATE_LIMIT)
    def post(self):
        try:
            data = schema.load(request.json)
            _success, response, status = get_strategy_positions(data["apikey"], data["strategy"])
            return make_response(jsonify(response), status)
        except ValidationError as err:
            return make_response(jsonify({"status": "error", "message": err.messages}), 400)
        except Exception as err:
            logger.exception("Unexpected error in strategypositions endpoint: %s", err)
            return make_response(
                jsonify({"status": "error", "message": "An unexpected error occurred"}), 500
            )
