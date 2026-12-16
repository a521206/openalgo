"""Give each existing authenticated broker session a stable OpenAlgo account ID."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.auth_db import ensure_account_id_column


if __name__ == "__main__":
    ensure_account_id_column()
    print("Stable brokerage account IDs are ready.")
