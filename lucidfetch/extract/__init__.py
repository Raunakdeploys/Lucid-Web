"""
Extract stage public interface.

Takes the top chunks from the ranking stage, concatenates them into a
token-budgeted context, calls an LLM, and returns structured values for the
requested extraction keys.

Pick an adapter explicitly:

    from lucidfetch.extract import ClaudeExtractor
    extractor = ClaudeExtractor()
    values = extractor.extract(
        chunks=top_chunks,
        keys={
            "accuracy": "measurement accuracy including units and conditions",
            "range": "full measurement range with units",
            "resolution": "smallest measurable increment with units",
        },
    )
"""

from lucidfetch.extract.base import AbstractExtractor, build_context
from lucidfetch.extract.claude import ClaudeExtractor
from lucidfetch.extract.gemini import GeminiExtractor
from lucidfetch.extract.gpt import GPTExtractor
from lucidfetch.extract.groq import GroqExtractor

__all__ = [
    "AbstractExtractor",
    "ClaudeExtractor",
    "GPTExtractor",
    "GeminiExtractor",
    "GroqExtractor",
    "build_context",
]
