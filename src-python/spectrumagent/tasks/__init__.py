"""Shared admission protocol; production adapters/authorization are opt-in."""
from .schema import Caller, Request, Authorization, InputEvidence, Result, Output, Resolution
from .service import TaskProtocol, Adapter, Registry

__all__ = ['Caller', 'Request', 'Authorization', 'InputEvidence', 'Result', 'Output',
           'Resolution', 'TaskProtocol', 'Adapter', 'Registry']
