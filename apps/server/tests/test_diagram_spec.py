import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pydantic import ValidationError

from app.diagram_spec import MAX_EDGES, MAX_LABEL_LENGTH, MAX_NODES, MAX_TITLE_LENGTH, DiagramSpec


def valid_spec_dict(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "title": "Example",
        "direction": "vertical",
        "nodes": [{"id": "a", "label": "Node A"}, {"id": "b", "label": "Node B"}],
        "edges": [{"source": "a", "target": "b", "label": "connects to"}],
    }
    base.update(overrides)
    return base


class DiagramSpecTest(unittest.TestCase):
    def test_valid_spec_is_accepted(self) -> None:
        spec = DiagramSpec.model_validate(valid_spec_dict())
        self.assertEqual(spec.title, "Example")
        self.assertEqual(spec.direction, "vertical")
        self.assertEqual(len(spec.nodes), 2)
        self.assertEqual(len(spec.edges), 1)

    def test_title_and_edges_are_optional(self) -> None:
        spec = DiagramSpec.model_validate({"nodes": [{"id": "a", "label": "Node A"}]})
        self.assertIsNone(spec.title)
        self.assertEqual(spec.edges, [])
        self.assertEqual(spec.direction, "vertical")

    def test_horizontal_direction_is_accepted(self) -> None:
        spec = DiagramSpec.model_validate(valid_spec_dict(direction="horizontal"))
        self.assertEqual(spec.direction, "horizontal")

    def test_invalid_direction_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            DiagramSpec.model_validate(valid_spec_dict(direction="diagonal"))

    def test_empty_nodes_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            DiagramSpec.model_validate(valid_spec_dict(nodes=[]))

    def test_too_many_nodes_is_rejected(self) -> None:
        nodes = [{"id": f"n{i}", "label": f"Node {i}"} for i in range(MAX_NODES + 1)]
        with self.assertRaises(ValidationError):
            DiagramSpec.model_validate(valid_spec_dict(nodes=nodes, edges=[]))

    def test_too_many_edges_is_rejected(self) -> None:
        nodes = [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]
        edges = [{"source": "a", "target": "b"} for _ in range(MAX_EDGES + 1)]
        with self.assertRaises(ValidationError):
            DiagramSpec.model_validate(valid_spec_dict(nodes=nodes, edges=edges))

    def test_duplicate_node_id_is_rejected(self) -> None:
        nodes = [{"id": "a", "label": "First"}, {"id": "a", "label": "Second"}]
        with self.assertRaises(ValidationError):
            DiagramSpec.model_validate(valid_spec_dict(nodes=nodes, edges=[]))

    def test_empty_node_label_is_rejected(self) -> None:
        nodes = [{"id": "a", "label": "   "}]
        with self.assertRaises(ValidationError):
            DiagramSpec.model_validate(valid_spec_dict(nodes=nodes, edges=[]))

    def test_node_label_over_limit_is_rejected(self) -> None:
        nodes = [{"id": "a", "label": "x" * (MAX_LABEL_LENGTH + 1)}]
        with self.assertRaises(ValidationError):
            DiagramSpec.model_validate(valid_spec_dict(nodes=nodes, edges=[]))

    def test_title_over_limit_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            DiagramSpec.model_validate(valid_spec_dict(title="x" * (MAX_TITLE_LENGTH + 1)))

    def test_edge_referencing_unknown_source_is_rejected(self) -> None:
        nodes = [{"id": "a", "label": "A"}]
        edges = [{"source": "missing", "target": "a"}]
        with self.assertRaises(ValidationError):
            DiagramSpec.model_validate(valid_spec_dict(nodes=nodes, edges=edges))

    def test_edge_referencing_unknown_target_is_rejected(self) -> None:
        nodes = [{"id": "a", "label": "A"}]
        edges = [{"source": "a", "target": "missing"}]
        with self.assertRaises(ValidationError):
            DiagramSpec.model_validate(valid_spec_dict(nodes=nodes, edges=edges))

    def test_node_group_is_optional_and_accepted(self) -> None:
        nodes = [{"id": "a", "label": "A", "group": "Backend"}]
        spec = DiagramSpec.model_validate(valid_spec_dict(nodes=nodes, edges=[]))
        self.assertEqual(spec.nodes[0].group, "Backend")

    def test_hostile_label_is_accepted_as_plain_text(self) -> None:
        # DiagramSpec has no markup concept at all — a label containing
        # something that looks like markup is just a string to validate
        # by length, never interpreted. Escaping on render is the
        # renderer's job (see test_visual_explanation_producer.py).
        nodes = [{"id": "a", "label": "<script>alert(1)</script>"}]
        spec = DiagramSpec.model_validate(valid_spec_dict(nodes=nodes, edges=[]))
        self.assertEqual(spec.nodes[0].label, "<script>alert(1)</script>")


if __name__ == "__main__":
    unittest.main()
