"""Register all SQLAlchemy tables in every entry point using this package."""

from .account import Account
from .audit import Audit
from .bench import BenchHandover, BenchSchedule, BenchStart
from .dataset import Dataset
from .review import Review
from .run import Run

__all__ = ['Account', 'Audit', 'BenchHandover', 'BenchSchedule', 'BenchStart',
           'Dataset', 'Review', 'Run']
