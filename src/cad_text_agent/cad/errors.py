"""Friendly exceptions raised by the CAD input/output layer."""

from __future__ import annotations


class CadIOError(RuntimeError):
    """Base class for an expected, user-facing CAD I/O failure."""


class UnsupportedCadFormatError(CadIOError):
    """Raised when a source or destination is not DXF/DWG."""


class CadProviderUnavailableError(CadIOError):
    """Raised when no installed provider can safely perform an operation."""


class CadReadError(CadIOError):
    """Raised when a drawing cannot be decoded."""


class CadWriteError(CadIOError):
    """Raised when a converted drawing cannot be written safely."""


class CadTimeoutError(CadIOError):
    """Raised when a CAD operation exceeds its configured time limit."""
