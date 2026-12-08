"""TASK-05 11.1 pure operator framework; no IO, recipe DB or comparison engine."""
from . import operators, schema
from .operators.standardize import standardize
from .operators.crop import crop
from .operators.resample import resample
from .operators.pca import pca
from .operators.mnf import mnf
from .operators.ica import ica
from .operators.continuum import continuum
from .registry import OperatorRegistry, OperatorVersionStale, PipelineResult, PreprocessError
from spectrumagent.operator_catalog import image_bindings


def builtin_registry():
    registry = OperatorRegistry()
    for name, version, model, impl in image_bindings():
        # Preserve public kernel injection points, including no-refit tests.
        impl = globals().get(name, getattr(operators, impl.__name__, impl))
        registry.register(name, version, model, impl)
    return registry


__all__ = ["builtin_registry", "OperatorRegistry", "OperatorVersionStale", "PipelineResult", "PreprocessError"]
