from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from typing import Any, Callable, Dict, List, Optional, Literal
from uuid import uuid4

# ============================================================
# Models
# ============================================================

class NodeConfig(BaseModel):
    """
    One node in the workflow graph.
    - id: unique node name
    - tool: name of the tool (function) to call
    - next: next node id (if no branching)
    - branch_condition: name of condition function (optional)
    - on_true / on_false: next node depending on condition
    """
    id: str
    tool: str
    next: Optional[str] = None
    branch_condition: Optional[str] = None
    on_true: Optional[str] = None
    on_false: Optional[str] = None


class LoopConfig(BaseModel):
    """
    Simple loop configuration:
    - node_id: node to repeatedly run
    - condition: name of condition function that returns True to keep looping
    - max_iterations: safety limit
    """
    node_id: str
    condition: str
    max_iterations: int = 10


class GraphCreateRequest(BaseModel):
    """
    Request body for /graph/create
    """
    nodes: List[NodeConfig]
    start_node: str
    loop: Optional[LoopConfig] = None


class StepLog(BaseModel):
    """
    A single step in the execution log.
    """
    node_id: str
    state_snapshot: Dict[str, Any]
    message: Optional[str] = None


class Graph(BaseModel):
    """
    Internal representation of a graph.
    """
    id: str
    nodes: Dict[str, NodeConfig]
    start_node: str
    loop: Optional[LoopConfig] = None


class RunState(BaseModel):
    """
    Represents a workflow run.
    """
    run_id: str
    graph_id: str
    current_state: Dict[str, Any]
    status: Literal["running", "completed", "error"]
    log: List[StepLog] = []


class GraphRunRequest(BaseModel):
    """
    Request body for /graph/run
    """
    graph_id: str
    initial_state: Dict[str, Any]


# ============================================================
# Tool & Condition Registry
# ============================================================

tool_registry: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {}
condition_registry: Dict[str, Callable[[Dict[str, Any]], bool]] = {}


def register_tool(name: str):
    """
    Decorator to register a tool function.
    Tool signature: (state: dict) -> dict
    """
    def decorator(func: Callable[[Dict[str, Any]], Dict[str, Any]]):
        tool_registry[name] = func
        return func
    return decorator


def register_condition(name: str):
    """
    Decorator to register a condition function.
    Condition signature: (state: dict) -> bool
    """
    def decorator(func: Callable[[Dict[str, Any]], bool]):
        condition_registry[name] = func
        return func
    return decorator


# ============================================================
# Example Workflow Tools: Option B (Summarization + Refinement)
# ============================================================

@register_tool("split_text")
def split_text_tool(state: Dict[str, Any]) -> Dict[str, Any]:
    """
    Step 1: Split text into chunks.
    Inputs:
        state["text"] (str)
        state["chunk_size"] (int, optional) - default 200
    Outputs:
        state["chunks"] (List[str])
    """
    text = state.get("text", "")
    chunk_size = state.get("chunk_size", 200)

    if not text:
        chunks: List[str] = []
    else:
        chunks = [text[i:i + chunk_size] for i in range(0, len(text), chunk_size)]

    return {**state, "chunks": chunks}


@register_tool("generate_summaries")
def generate_summaries_tool(state: Dict[str, Any]) -> Dict[str, Any]:
    """
    Step 2: Generate a short summary for each chunk.
    Simple rule-based: take first N words from each chunk.
    Inputs:
        state["chunks"] (List[str])
        state["summary_chunk_words"] (int, optional) - default 30
    Outputs:
        state["summaries"] (List[str])
    """
    chunks: List[str] = state.get("chunks", [])
    max_words = state.get("summary_chunk_words", 30)

    summaries: List[str] = []
    for chunk in chunks:
        words = chunk.split()
        summaries.append(" ".join(words[:max_words]))

    return {**state, "summaries": summaries}


@register_tool("merge_summaries")
def merge_summaries_tool(state: Dict[str, Any]) -> Dict[str, Any]:
    """
    Step 3: Merge all chunk summaries into one text.
    Inputs:
        state["summaries"] (List[str])
    Outputs:
        state["merged_summary"], state["final_summary"]
    """
    summaries: List[str] = state.get("summaries", [])
    merged = " ".join(summaries)
    # also store as final_summary initially
    return {**state, "merged_summary": merged, "final_summary": merged}


@register_tool("refine_summary")
def refine_summary_tool(state: Dict[str, Any]) -> Dict[str, Any]:
    """
    Step 4: Refine final summary until under length limit.
    Very simple rule: if too long, truncate to limit at word boundary.
    Inputs:
        state["final_summary"] or state["merged_summary"]
        state["summary_limit"] (int, optional) - default 300 chars
    Outputs:
        state["final_summary"]
        state["too_long"] (bool)
    """
    summary: str = state.get("final_summary") or state.get("merged_summary") or ""
    limit: int = state.get("summary_limit", 300)

    if len(summary) <= limit:
        too_long = False
        refined = summary
    else:
        # cut at word boundary if possible
        base = summary[:limit]
        refined = base.rsplit(" ", 1)[0] if " " in base else base
        too_long = True

    new_state = {**state, "final_summary": refined, "too_long": too_long}
    return new_state


@register_condition("summary_too_long")
def summary_too_long_condition(state: Dict[str, Any]) -> bool:
    """
    Returns True if we should run refine_summary again.
    """
    return bool(state.get("too_long", False))


# ============================================================
# Graph Engine (in-memory)
# ============================================================

graphs: Dict[str, Graph] = {}
runs: Dict[str, RunState] = {}


async def execute_graph(graph: Graph, initial_state: Dict[str, Any]) -> RunState:
    """
    Execute a graph from start_node until there's no next node.
    Supports:
    - sequential execution
    - branching via branch_condition
    - simple loop via LoopConfig
    """
    run_id = str(uuid4())
    run_state = RunState(
        run_id=run_id,
        graph_id=graph.id,
        current_state=initial_state.copy(),
        status="running",
        log=[],
    )
    runs[run_id] = run_state

    state = initial_state.copy()
    node_id = graph.start_node
    loop_conf = graph.loop
    loop_counter = 0

    try:
        while node_id:
            node_cfg = graph.nodes.get(node_id)
            if not node_cfg:
                raise ValueError(f"Node '{node_id}' not found in graph")

            tool = tool_registry.get(node_cfg.tool)
            if not tool:
                raise ValueError(f"Tool '{node_cfg.tool}' not registered")

            # Execute tool
            result_state = tool(state)
            if result_state is None:
                result_state = state
            state = result_state

            # Log after node execution
            run_state.log.append(
                StepLog(
                    node_id=node_id,
                    state_snapshot=state.copy(),
                    message=f"Executed node '{node_id}' with tool '{node_cfg.tool}'",
                )
            )
            run_state.current_state = state

            # Branching
            next_node = node_cfg.next
            if node_cfg.branch_condition:
                cond_fn = condition_registry.get(node_cfg.branch_condition)
                if not cond_fn:
                    raise ValueError(
                        f"Condition '{node_cfg.branch_condition}' not registered"
                    )
                cond_result = cond_fn(state)
                next_node = node_cfg.on_true if cond_result else node_cfg.on_false

            # Looping
            if loop_conf and node_id == loop_conf.node_id:
                cond_fn = condition_registry.get(loop_conf.condition)
                if not cond_fn:
                    raise ValueError(f"Condition '{loop_conf.condition}' not registered")

                if cond_fn(state):
                    loop_counter += 1
                    if loop_counter >= loop_conf.max_iterations:
                        run_state.log.append(
                            StepLog(
                                node_id=node_id,
                                state_snapshot=state.copy(),
                                message=(
                                    f"Max iterations {loop_conf.max_iterations} "
                                    f"reached; exiting loop."
                                ),
                            )
                        )
                        next_node = None
                    else:
                        # loop back to same node
                        next_node = loop_conf.node_id
                # else: just follow existing next_node (loop ends)

            node_id = next_node

        run_state.status = "completed"
    except Exception as e:
        run_state.status = "error"
        run_state.log.append(
            StepLog(
                node_id=node_id or "UNKNOWN",
                state_snapshot=state.copy(),
                message=f"Error: {e}",
            )
        )
        run_state.current_state = state

    runs[run_id] = run_state
    return run_state


# ============================================================
# FastAPI App & Endpoints
# ============================================================

app = FastAPI(title="Tredence AI Engineering Assignment - Workflow Engine")


@app.post("/graph/create")
async def create_graph(payload: GraphCreateRequest):
    """
    Create a new graph.

    Example JSON body:
    {
      "start_node": "split_text",
      "nodes": [
        {"id": "split_text", "tool": "split_text", "next": "generate_summaries"},
        {"id": "generate_summaries", "tool": "generate_summaries", "next": "merge_summaries"},
        {"id": "merge_summaries", "tool": "merge_summaries", "next": "refine_summary"},
        {"id": "refine_summary", "tool": "refine_summary"}
      ],
      "loop": {
        "node_id": "refine_summary",
        "condition": "summary_too_long",
        "max_iterations": 5
      }
    }
    """
    node_map = {node.id: node for node in payload.nodes}
    if payload.start_node not in node_map:
        raise HTTPException(status_code=400, detail="start_node must be one of the node IDs")

    graph_id = str(uuid4())
    graph = Graph(id=graph_id, nodes=node_map, start_node=payload.start_node, loop=payload.loop)
    graphs[graph_id] = graph
    return {"graph_id": graph_id}


@app.post("/graph/run")
async def run_graph(payload: GraphRunRequest):
    """
    Run an existing graph with an initial state.

    Example JSON body:
    {
      "graph_id": "your-graph-id",
      "initial_state": {
        "text": "long text here...",
        "summary_limit": 300,
        "chunk_size": 200,
        "summary_chunk_words": 30
      }
    }
    """
    graph = graphs.get(payload.graph_id)
    if not graph:
        raise HTTPException(status_code=404, detail="Graph not found")

    run_state = await execute_graph(graph, payload.initial_state)
    return {
        "run_id": run_state.run_id,
        "status": run_state.status,
        "final_state": run_state.current_state,
        "log": run_state.log,
    }


@app.get("/graph/state/{run_id}")
async def get_run_state(run_id: str):
    """
    Get state + log of a given run.
    """
    run_state = runs.get(run_id)
    if not run_state:
        raise HTTPException(status_code=404, detail="Run not found")
    return run_state


# ============================================================
# Helper: Pre-create Example Summarization Graph on Startup
# ============================================================

EXAMPLE_GRAPH_ID = "example-summarization-graph"


@app.on_event("startup")
async def create_example_graph():
    """
    On startup, automatically create the Option B (Summarization) workflow
    so you can immediately test /graph/run without calling /graph/create.
    """
    nodes = [
        NodeConfig(id="split_text", tool="split_text", next="generate_summaries"),
        NodeConfig(id="generate_summaries", tool="generate_summaries", next="merge_summaries"),
        NodeConfig(id="merge_summaries", tool="merge_summaries", next="refine_summary"),
        NodeConfig(id="refine_summary", tool="refine_summary", next=None),
    ]
    loop = LoopConfig(node_id="refine_summary", condition="summary_too_long", max_iterations=5)

    node_map = {node.id: node for node in nodes}
    graph = Graph(id=EXAMPLE_GRAPH_ID, nodes=node_map, start_node="split_text", loop=loop)
    graphs[EXAMPLE_GRAPH_ID] = graph

    print(f"Example summarization graph created with id='{EXAMPLE_GRAPH_ID}'")
