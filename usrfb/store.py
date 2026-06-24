"""PostgreSQL store for user feedback."""

from __future__ import annotations

import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)


class FeedbackStore:
    """Manages the user_feedback table in PostgreSQL."""

    DDL = """
    CREATE TABLE IF NOT EXISTS user_feedback (
        id SERIAL PRIMARY KEY,
        session_id VARCHAR(255) NOT NULL,
        message_index INTEGER NOT NULL,
        question TEXT NOT NULL,
        answer TEXT NOT NULL,
        rating VARCHAR(10) NOT NULL CHECK (rating IN ('up', 'down')),
        comment TEXT,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_feedback_session ON user_feedback(session_id);
    CREATE INDEX IF NOT EXISTS idx_feedback_rating ON user_feedback(rating);
    """

    def __init__(self, dsn: Optional[str] = None):
        self._dsn = dsn or os.getenv("PG_DSN") or os.getenv("DATABASE_URL")
        if not self._dsn:
            raise RuntimeError("No PostgreSQL DSN configured (PG_DSN or DATABASE_URL)")
        self._table_ensured = False

    def _get_connection(self):
        import psycopg
        return psycopg.connect(self._dsn)

    def ensure_table(self) -> None:
        """Create the user_feedback table if it doesn't exist."""
        if self._table_ensured:
            return
        try:
            with self._get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(self.DDL)
                conn.commit()
            self._table_ensured = True
            logger.info("user_feedback table ensured")
        except Exception:
            logger.exception("Failed to ensure user_feedback table")
            raise

    def save_feedback(
        self,
        session_id: str,
        message_index: int,
        question: str,
        answer: str,
        rating: str,
        comment: Optional[str] = None,
    ) -> int:
        """Insert a feedback row and return its id."""
        self.ensure_table()
        sql = """
        INSERT INTO user_feedback (session_id, message_index, question, answer, rating, comment)
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING id;
        """
        with self._get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (session_id, message_index, question, answer, rating, comment))
                row_id = cur.fetchone()[0]
            conn.commit()
        logger.info("Feedback saved: id=%d session=%s rating=%s", row_id, session_id, rating)
        return row_id
