from typing import Optional
from pydantic import BaseModel, ConfigDict, Field


class File(BaseModel):
    path: str = Field(description="Relative path of the file to create, e.g. 'index.html'")
    purpose: str = Field(description="Purpose of the file, e.g. 'main application logic'")


class Plan(BaseModel):
    """Planner output - the 'Jira story' level view of the project."""
    name: str = Field(description="Name of the app to build")
    description: str = Field(description="One-line description of the app")
    techstack: str = Field(description="Tech stack, e.g. 'HTML, CSS, vanilla JavaScript'")
    features: list[str] = Field(description="List of features the app must have")
    files: list[File] = Field(description="Files to be created, each with a path and purpose")


class ImplementationTask(BaseModel):
    filepath: str = Field(description="Path of the file to modify/create")
    task_description: str = Field(
        description="Detailed implementation task: variables, functions, classes, "
        "DOM ids, imports and how this file integrates with the others"
    )


class TaskPlan(BaseModel):
    """Architect output - ordered, per-file implementation steps."""
    implementation_steps: list[ImplementationTask] = Field(
        description="Ordered list of per-file implementation tasks"
    )
    plan: Optional[Plan] = Field(default=None, description="The original plan")
    model_config = ConfigDict(arbitrary_types_allowed=True)
