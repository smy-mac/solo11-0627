"""Lossless GOR1 / GOC1 outline exchange."""
from .codec import CodecError, Limits
from .stream import Decoder, Encoder, glyph

__all__ = ['CodecError', 'Limits', 'Decoder', 'Encoder', 'glyph']
