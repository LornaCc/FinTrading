"""Optional domestic financial datasets; importing this module never imports an SDK."""

from .service import DATASETS, DomesticDataService

__all__ = ["DATASETS", "DomesticDataService"]
