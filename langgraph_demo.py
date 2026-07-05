"""
LangGraph demo — a minimal agent that:
  1. Calls a fake LLM
  2. If LLM wants a tool → runs it → loops back to LLM
  3. If LLM is done → stops

Run: python langgraph_demo.py
No API key needed — fake LLM simulates the tool-use pattern.
"""
from typing import TypedDict, Annotated
from langgraph.graph import StateGraph, END
from langgraph.graph.message import add_messages
from langchain_core.messages import HumanMessage, AIMessage, ToolMessage


# ─────────────────────────────────────────────
# 1. STATE  — the shared dict all nodes see
# ─────────────────────────────────────────────
class State(TypedDict):
    messages: Annotated[list, add_messages]   # add_messages = append, not overwrite


# ─────────────────────────────────────────────
# 2. FAKE LLM
#    Turn 1 → asks for weather tool
#    Turn 2 → gives final answer
# ─────────────────────────────────────────────
call_count = 0

def fake_llm(messages):
    global call_count
    call_count += 1
    if call_count == 1:
        # Simulate LLM requesting a tool call
        return AIMessage(
            content="",
            tool_calls=[{"id": "call_1", "name": "get_weather", "args": {"city": "Chennai"}}]
        )
    else:
        return AIMessage(content="Chennai is 38°C and sunny. That's the final answer!")


# ─────────────────────────────────────────────
# 3. NODES  — plain Python functions
# ─────────────────────────────────────────────
def call_llm(state: State) -> dict:
    print(f"\n>>> NODE: call_llm  (conversation so far: {len(state['messages'])} messages)")
    response = fake_llm(state["messages"])
    if response.tool_calls:
        print(f"    LLM wants tool: {response.tool_calls[0]['name']}({response.tool_calls[0]['args']})")
    else:
        print(f"    LLM final answer: {response.content}")
    return {"messages": [response]}


def run_tool(state: State) -> dict:
    last = state["messages"][-1]
    tool_call = last.tool_calls[0]
    print(f"\n>>> NODE: run_tool  → calling {tool_call['name']}({tool_call['args']})")
    result = "weather=38C, sunny"
    print(f"    tool result: {result}")
    return {"messages": [ToolMessage(content=result, tool_call_id=tool_call["id"])]}


# ─────────────────────────────────────────────
# 4. EDGE  — decides what runs after call_llm
# ─────────────────────────────────────────────
def route(state: State) -> str:
    last = state["messages"][-1]
    if hasattr(last, "tool_calls") and last.tool_calls:
        return "run_tool"
    return END


# ─────────────────────────────────────────────
# 5. BUILD THE GRAPH
# ─────────────────────────────────────────────
graph = StateGraph(State)

graph.add_node("call_llm", call_llm)
graph.add_node("run_tool", run_tool)

graph.set_entry_point("call_llm")

graph.add_conditional_edges("call_llm", route, {
    "run_tool": "run_tool",
    END: END,
})

graph.add_edge("run_tool", "call_llm")   # tool result → back to LLM

app = graph.compile()


# ─────────────────────────────────────────────
# 6. RUN IT
# ─────────────────────────────────────────────
print("=" * 55)
print("LangGraph demo — weather agent")
print("=" * 55)

result = app.invoke({
    "messages": [HumanMessage(content="What's the weather in Chennai?")]
})

print("\n" + "=" * 55)
print("Full conversation history in State:")
for msg in result["messages"]:
    label = msg.__class__.__name__
    content = msg.tool_calls[0] if hasattr(msg, "tool_calls") and msg.tool_calls else msg.content
    print(f"  [{label}] {content}")
print("=" * 55)
