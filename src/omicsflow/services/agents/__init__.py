"""Specialised agents.

Each agent returns an :class:`AgentResponse` (see ``base``) carrying its
evidence, warnings and an explicit ``degraded`` flag. Nothing here claims an
action was executed — agents recommend, the task runner executes.
"""
from omicsflow.services.agents.base import AgentResponse, BaseAgent
from omicsflow.services.agents.data_steward import data_steward
from omicsflow.services.agents.literature_agent import literature_agent
from omicsflow.services.agents.orchestrator import orchestrator
from omicsflow.services.agents.param_optimizer import param_optimizer
from omicsflow.services.agents.pipeline_advisor import pipeline_advisor
from omicsflow.services.agents.qc_sentinel import qc_sentinel
from omicsflow.services.agents.results_interpreter import results_interpreter

__all__ = [
    "AgentResponse",
    "BaseAgent",
    "data_steward",
    "pipeline_advisor",
    "param_optimizer",
    "results_interpreter",
    "qc_sentinel",
    "literature_agent",
    "orchestrator",
]
