"""Общие утилиты ботов."""

from __future__ import annotations

import logging


def configure_logging(level='INFO'):
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format='%(asctime)s %(levelname)s %(name)s: %(message)s',
    )


def split_csv(value):
    if not value:
        return []
    return [part.strip() for part in str(value).split(',') if part.strip()]
