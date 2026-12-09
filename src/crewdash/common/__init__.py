"""Definitions shared by several crew-dash components.

A leaf package: it imports the standard library only, never another crewdash
package, so every component may import it at module level.

* ``crewdash.common.columns``: table column lists and vocabularies that follow
  ``contracts/ddl`` and ``contracts/event.schema.json``.
* ``crewdash.common.stamps``: lenient parsing of stored ISO 8601 stamps.
* ``crewdash.common.gates``: the gate-wait pairing rule (ingest, the API's step
  rows, and DET-13; the store rollup holds its SQL twin).
"""
