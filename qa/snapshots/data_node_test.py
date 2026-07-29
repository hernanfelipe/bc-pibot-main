from qa.snapshots import load_agent_state
from orchestrator.graph.nodes.data import make_data_node

state = load_agent_state("qa/snapshots/states/0001-cual-fue-ultimo-producto-interno-bruto-o-pib.json")

print(state["question"])
print(state["route_decision"])
print(state["classification"].routing.scores)
print(state["classification"].series.calc_mode.label)
print(state["classification"].series.entities.normalized)

make_data_node(None)(state, writer=None)            # se lo pasas al nodo tal cual