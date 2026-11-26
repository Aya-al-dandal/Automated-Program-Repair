"""Names for the identifiers used across the pipeline.

These are plain strings. The aliases exist only to make signatures easier
to read: a function that takes a StageId tells the reader what kind
of string it expects. They add no checks at run time.
"""

JobId = str
"""Unique identifier of a job, created by the Backend when a case is submitted."""

StageId = str
"""Identifier of a pipeline stage, for example "S1", "S14" or "S18.1".

The set of valid stage identifiers is defined by the pipeline
specification file, not by the code.
"""
