"""Single-volume virtual tape service.

Run directly::

    python3 -m tape.server --volume data/volume.db --port 8000

or with Docker Compose::

    docker compose up --build
"""

__version__ = "1.0.0"

from .storage import (  # noqa: E402
    FileSpec,
    Retrieval,
    TapeError,
    TapeStore,
    UnknownReceipt,
    UnknownVolume,
    WriteResult,
)

__all__ = [
    "FileSpec",
    "Retrieval",
    "TapeError",
    "TapeStore",
    "UnknownReceipt",
    "UnknownVolume",
    "WriteResult",
]
