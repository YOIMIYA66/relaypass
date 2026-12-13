"""Topological layer computation and ASCII/Mermaid/JSON rendering for declarative flow DAGs."""

from __future__ import annotations

import json
from typing import Any

from .core import RelayError
from .flow_spec import FlowSpec, StepSpec, execution_layers

GRAPH_FORMATS = ("ascii", "mermaid", "json")


def _label(step: StepSpec) -> str:
    if step.kind == "synthesize":
        return f"synthesize: {', '.join(step.agents)} -> {step.synthesizer}"
    label = f"{step.kind}: {step.agent}"
    if step.kind == "cycle":
        label += f" <- {step.reviewer}" if step.reviewer else " (self-review)"
    return label


def _node(step: StepSpec, layer: int) -> dict[str, Any]:
    return {
        "id": step.id,
        "kind": step.kind,
        "layer": layer,
        "depends_on": list(step.depends_on),
        "agent": step.agent,
        "reviewer": step.reviewer,
        "agents": list(step.agents),
        "synthesizer": step.synthesizer,
        "label": _label(step),
    }


def build_flow_graph(spec: FlowSpec) -> dict[str, Any]:
    layers = execution_layers(spec)
    layer_of = {step.id: index for index, layer in enumerate(layers) for step in layer}
    edges = [{"from": parent, "to": step.id} for step in spec.steps for parent in step.depends_on]
    return {
        "flow_id": spec.id,
        "step_count": len(spec.steps),
        "edge_count": len(edges),
        "layer_count": len(layers),
        "has_parallel_layers": any(len(layer) > 1 for layer in layers),
        "layers": [[step.id for step in layer] for layer in layers],
        "nodes": [_node(step, layer_of[step.id]) for step in spec.steps],
        "edges": edges,
    }


def _render_ascii(graph: dict[str, Any]) -> str:
    header = (
        f"Flow: {graph['flow_id'] or '(unnamed)'} "
        f"({graph['step_count']} steps, {graph['layer_count']} layers, {graph['edge_count']} edges)"
    )
    lines = [header]
    nodes = {node["id"]: node for node in graph["nodes"]}
    for index, layer in enumerate(graph["layers"]):
        lines.append(f"Layer {index}" + (" [parallel]" if len(layer) > 1 else ""))
        for step_id in layer:
            node = nodes[step_id]
            line = f"  [{step_id}] ({node['label']})"
            if node["depends_on"]:
                line += f" <- {', '.join(node['depends_on'])}"
            lines.append(line)
    return "\n".join(lines) + "\n"


def render_flow_graph_ascii(spec: FlowSpec) -> str:
    return _render_ascii(build_flow_graph(spec))


def _mermaid_text(text: str) -> str:
    return " ".join(text.split()).replace('"', "'")


def render_flow_graph_mermaid(spec: FlowSpec) -> str:
    node_ids = {step.id: f"n{index}" for index, step in enumerate(spec.steps)}
    lines = ["flowchart TD"]
    for step in spec.steps:
        lines.append(f'    {node_ids[step.id]}["{_mermaid_text(f"{step.id} ({_label(step)})")}"]')
    for step in spec.steps:
        lines.extend(f"    {node_ids[parent]} --> {node_ids[step.id]}" for parent in step.depends_on)
    return "\n".join(lines) + "\n"


def render_flow_graph(spec: FlowSpec, *, fmt: str = "ascii") -> dict[str, Any]:
    normalized = fmt.strip().lower()
    if normalized not in GRAPH_FORMATS:
        raise RelayError(
            "invalid_args",
            f"Unknown graph format {fmt!r}; expected one of {', '.join(GRAPH_FORMATS)}",
        )
    graph = build_flow_graph(spec)
    if normalized == "ascii":
        content = _render_ascii(graph)
    elif normalized == "mermaid":
        content = render_flow_graph_mermaid(spec)
    else:
        content = json.dumps(graph, indent=2, ensure_ascii=False) + "\n"
    return {"format": normalized, "flow_id": spec.id, "graph": graph, "content": content}
