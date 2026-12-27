"""Graph assembly and the single entry point used by the rest of the app."""

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph

from src.config import settings
from src.graph import nodes
from src.graph.state import InterviewState
from src.langfuse_utils import get_callback_handler, trace_context


def build_graph(saver):
    """Build the stateful interview control graph with a durable checkpointer."""
    builder = StateGraph(InterviewState)
    builder.add_node("load_context", nodes.load_context)
    builder.add_node("select_question", nodes.select_question)
    builder.add_node("evaluate_answer", nodes.evaluate_answer)
    builder.add_node("generate_followup", nodes.generate_followup)
    builder.add_node("decide_transition", nodes.decide_transition)
    builder.add_node("answer_meta", nodes.answer_meta)

    builder.add_edge(START, "load_context")
    builder.add_conditional_edges(
        "load_context",
        nodes.route_phase,
        {
            "evaluate_answer": "evaluate_answer",
            "decide_transition": "decide_transition",
            "select_question": "select_question",
            "answer_meta": "answer_meta",
        },
    )
    builder.add_edge("evaluate_answer", "generate_followup")
    builder.add_edge("generate_followup", "decide_transition")
    builder.add_conditional_edges(
        "decide_transition",
        nodes.route_after_decision,
        {"select_question": "select_question", END: END},
    )
    builder.add_edge("select_question", END)
    builder.add_edge("answer_meta", END)
    return builder.compile(checkpointer=saver)


async def run_graph(session_id: str, phase: str, **payload):
    """Invoke one phase of the graph for a session, resuming its checkpointed state."""
    async with AsyncSqliteSaver.from_conn_string(settings.db_path) as saver:
        graph = build_graph(saver)
        config: dict = {
            "configurable": {"thread_id": session_id},
            "recursion_limit": 25,
            # Group graph spans by interview session in Langfuse.
            "metadata": {"langfuse_session_id": session_id, "langfuse_tags": ["graph"]},
        }
        handler = get_callback_handler()
        if handler is not None:
            config["callbacks"] = [handler]
        state = {"phase": phase, "session_id": session_id, **payload}
        with trace_context(session_id, tags=["graph"]):
            return await graph.ainvoke(state, config=config)
