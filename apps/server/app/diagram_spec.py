"""DiagramSpec: the internal contract between an agent's structured
diagram description and the Visual Explanation Producer's SVG renderer
(visual_explanation_producer.py). See
docs/decisions/artifacts-foundation-adr.md §3.2.

An agent never writes SVG (or any other markup) directly. It can only
emit this strictly validated, meaning-only shape — nodes, edges, labels,
optional grouping. The renderer is the only thing that ever produces
markup, and always from this validated shape, never from raw agent text.
This is what keeps the Visual Explanation Producer safe by construction,
rather than by sanitizing free-form agent output after the fact.

Deliberately small: no swimlanes, no spatial/wireframe layout, no free
drawing, no style/color fields an agent could influence. "phases" and
"project-plan stages" are not separate concepts here — they are simply a
sequence of nodes/edges, the same primitives as any other diagram.

Never a public API response type: an agent's reply contains this only as
an embedded fenced text block (see main.py's diagram-spec extraction),
parsed and discarded server-side. No endpoint returns a DiagramSpec.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

MAX_NODES = 30
MAX_EDGES = 60
MAX_LABEL_LENGTH = 80
MAX_TITLE_LENGTH = 120


class DiagramNode(BaseModel):
    id: str
    label: str
    group: str | None = None

    @field_validator("id")
    @classmethod
    def _id_not_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Node id must not be empty.")
        return value

    @field_validator("label")
    @classmethod
    def _label_within_limit(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Node label must not be empty.")
        if len(value) > MAX_LABEL_LENGTH:
            raise ValueError(f"Node label exceeds {MAX_LABEL_LENGTH} characters.")
        return value

    @field_validator("group")
    @classmethod
    def _group_within_limit(cls, value: str | None) -> str | None:
        if value is not None and len(value) > MAX_LABEL_LENGTH:
            raise ValueError(f"Node group exceeds {MAX_LABEL_LENGTH} characters.")
        return value


class DiagramEdge(BaseModel):
    source: str
    target: str
    label: str | None = None

    @field_validator("label")
    @classmethod
    def _edge_label_within_limit(cls, value: str | None) -> str | None:
        if value is not None and len(value) > MAX_LABEL_LENGTH:
            raise ValueError(f"Edge label exceeds {MAX_LABEL_LENGTH} characters.")
        return value


class DiagramSpec(BaseModel):
    title: str | None = None
    direction: Literal["vertical", "horizontal"] = "vertical"
    nodes: list[DiagramNode]
    edges: list[DiagramEdge] = Field(default_factory=list)

    @field_validator("title")
    @classmethod
    def _title_within_limit(cls, value: str | None) -> str | None:
        if value is not None and len(value) > MAX_TITLE_LENGTH:
            raise ValueError(f"Title exceeds {MAX_TITLE_LENGTH} characters.")
        return value

    @field_validator("nodes")
    @classmethod
    def _nodes_within_limit_and_unique(cls, value: list[DiagramNode]) -> list[DiagramNode]:
        if not value:
            raise ValueError("A diagram must have at least one node.")
        if len(value) > MAX_NODES:
            raise ValueError(f"Diagram exceeds {MAX_NODES} nodes.")
        seen_ids: set[str] = set()
        for node in value:
            if node.id in seen_ids:
                raise ValueError(f"Duplicate node id: {node.id!r}.")
            seen_ids.add(node.id)
        return value

    @field_validator("edges")
    @classmethod
    def _edges_within_limit(cls, value: list[DiagramEdge]) -> list[DiagramEdge]:
        if len(value) > MAX_EDGES:
            raise ValueError(f"Diagram exceeds {MAX_EDGES} edges.")
        return value

    @model_validator(mode="after")
    def _edges_reference_known_nodes(self) -> "DiagramSpec":
        node_ids = {node.id for node in self.nodes}
        for edge in self.edges:
            if edge.source not in node_ids:
                raise ValueError(f"Edge references unknown source node: {edge.source!r}.")
            if edge.target not in node_ids:
                raise ValueError(f"Edge references unknown target node: {edge.target!r}.")
        return self
