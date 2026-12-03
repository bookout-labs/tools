"""Typed delivery-facing subset of the pinned LangGraph 1.2.24 API."""

from collections.abc import Callable, Hashable, Iterator, Mapping
from typing import Generic, Literal, Protocol, Self, TypeVar, overload

from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.graph import Graph
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.runtime import Runtime
from langgraph.types import (
    Command,
    Interrupt,
    StateSnapshot,
    TasksStreamPart,
    UpdatesStreamPart,
)
from _typeshed import DataclassInstance

State = TypeVar("State")
Context = TypeVar("Context", bound=DataclassInstance | None)
Input = TypeVar("Input")
Output = TypeVar("Output")
SubgraphInput = TypeVar("SubgraphInput")
NodeState = TypeVar("NodeState", contravariant=True)
NodeContext = TypeVar("NodeContext", bound=DataclassInstance | None)

class RuntimeNode(Protocol[NodeState, NodeContext]):
    def __call__(
        self, state: NodeState, runtime: Runtime[NodeContext]
    ) -> Mapping[str, object]: ...

class GraphOutput(Generic[Output]):
    value: Output
    interrupts: tuple[Interrupt, ...]

class CompiledStateGraph(Generic[State, Context, Input, Output]):
    @property
    def builder(self) -> _GraphMetadata: ...
    def get_subgraphs(self) -> Iterator[tuple[str, object]]: ...
    @overload
    def invoke(
        self,
        input: Input | Command[str] | None,
        config: RunnableConfig | None = None,
        *,
        context: Context | None = None,
        durability: Literal["sync", "async", "exit"] | None = None,
        version: Literal["v2"],
    ) -> GraphOutput[Output]: ...
    @overload
    def invoke(
        self,
        input: Input | Command[str] | None,
        config: RunnableConfig | None = None,
        *,
        context: Context | None = None,
        durability: Literal["sync", "async", "exit"] | None = None,
        version: Literal["v1"] = "v1",
    ) -> Output: ...
    def stream(
        self,
        input: Input | Command[str] | None,
        config: RunnableConfig | None = None,
        *,
        context: Context | None = None,
        durability: Literal["sync", "async", "exit"] | None = None,
        stream_mode: list[Literal["updates", "tasks"]],
        subgraphs: bool = False,
        version: Literal["v2"],
    ) -> Iterator[UpdatesStreamPart | TasksStreamPart]: ...
    def get_state(
        self, config: RunnableConfig, *, subgraphs: bool = False
    ) -> StateSnapshot: ...
    def get_state_history(self, config: RunnableConfig) -> Iterator[StateSnapshot]: ...
    def update_state(
        self,
        config: RunnableConfig,
        values: Mapping[str, object] | Command[str],
        as_node: str | None = None,
    ) -> RunnableConfig: ...
    def get_graph(self) -> Graph: ...
    def with_config(self, config: RunnableConfig | None = None) -> Self: ...

class _BranchMetadata(Protocol):
    ends: dict[Hashable, str] | None

class _GraphMetadata(Protocol):
    nodes: Mapping[str, object]
    branches: Mapping[str, Mapping[str, _BranchMetadata]]

class StateGraph(Generic[State, Context, Input, Output]):
    nodes: Mapping[str, object]
    branches: Mapping[str, Mapping[str, _BranchMetadata]]
    def __init__(
        self,
        state_schema: type[State],
        *,
        input_schema: type[Input],
        output_schema: type[Output],
        context_schema: type[Context] | None = None,
    ) -> None: ...
    def add_node(
        self,
        node: str,
        action: Callable[[State], Mapping[str, object]]
        | RuntimeNode[State, Context]
        | CompiledStateGraph[State, None, SubgraphInput, State],
    ) -> StateGraph[State, Context, Input, Output]: ...
    def add_conditional_edges(
        self, source: str, path: Callable[[State], str], path_map: dict[str, str]
    ) -> StateGraph[State, Context, Input, Output]: ...
    def add_edge(
        self, start_key: str, end_key: str
    ) -> StateGraph[State, Context, Input, Output]: ...
    def compile(
        self, checkpointer: BaseCheckpointSaver[str] | None = None
    ) -> CompiledStateGraph[State, Context, Input, Output]: ...
