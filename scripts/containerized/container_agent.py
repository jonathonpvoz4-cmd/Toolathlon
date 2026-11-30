"""Run only the agent phase against an already prepared task workspace."""

import argparse
import asyncio
import json
import os
from typing import Any, Dict

from scripts.containerized.agent_budget import run_with_budget
from utils.general.agent_cleanup import AgentCleanupWatchdog, cleanup_watchdog
from scripts.containerized.task_bundle_schema import TASK_BUNDLE_SCHEMA_VERSION


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the agent in a workspace prepared by container_preprocess"
    )
    parser.add_argument("--bundle_file", default="/workspace/dumps/task_bundle.json")
    parser.add_argument("--with_proxy", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--allow_resume", action="store_true")
    parser.add_argument("--manual", action="store_true")
    parser.add_argument("--timeout-seconds", type=float, default=None)
    return parser.parse_args()


def consume_task_bundle(bundle_file: str) -> Dict[str, Any]:
    """Read and remove a trusted phase bundle before any agent/tool execution."""
    bundle_path = os.path.abspath(bundle_file)
    bundle: Dict[str, Any]
    try:
        with open(bundle_path, "r", encoding="utf-8") as f:
            bundle = json.load(f)
    finally:
        # Bundle contents include evaluator paths and task-specific token material.
        # Refuse to launch the agent if the file cannot be made inaccessible.
        if os.path.exists(bundle_path):
            os.unlink(bundle_path)

    if not isinstance(bundle, dict):
        raise TypeError("task bundle must contain a JSON object")
    if bundle.get("schema_version") != TASK_BUNDLE_SCHEMA_VERSION:
        raise ValueError(
            "unsupported task bundle schema_version: "
            f"{bundle.get('schema_version')!r}; expected {TASK_BUNDLE_SCHEMA_VERSION}"
        )
    if not isinstance(bundle.get("resolved_task_config"), dict):
        raise ValueError("task bundle is missing resolved_task_config")
    if not isinstance(bundle.get("eval_config"), dict):
        raise ValueError("task bundle is missing eval_config")
    return bundle


async def run_agent_phase(
    bundle: Dict[str, Any],
    *,
    debug: bool = False,
    allow_resume: bool = False,
    manual: bool = False,
    timeout_seconds: float | None = None,
):
    """Hydrate trusted phase state and run the common agent lifecycle only."""
    from utils.answer_material_policy import (
        MERGE_TASK, license_targets_from_bundle, license_task_targets, merge_source_policy,
    )
    from utils.api_model.interrupted_stream import stream_output_dir
    from utils.data_structures.task_config import TaskConfig
    from utils.openai_agents_monkey_patch import custom_mcp_util, custom_run_impl  # noqa: F401
    from utils.roles.task_agent import TaskStatus
    from utils.task_runner.runner import TaskRunner

    resolved_config = bundle["resolved_task_config"]
    task_config = TaskConfig.from_resolved_dict(resolved_config)
    targets = license_targets_from_bundle(bundle)
    task_dir = resolved_config["task_dir"].rstrip('/')
    mcp_config, agent_config, user_config = TaskRunner.load_configs(
        bundle["eval_config"]
    )

    token = stream_output_dir.set(task_config.task_root)
    policy_token = license_task_targets.set(targets)
    merge_token = merge_source_policy.set(task_dir == MERGE_TASK)
    try:
        operation = TaskRunner.run_single_task(
            task_config=task_config,
            agent_config=agent_config,
            user_config=user_config,
            mcp_config=mcp_config,
            debug=debug,
            allow_resume=allow_resume,
            manual=manual,
            single_turn_mode=task_config.single_turn_mode,
            workspace_prepared=True,
        )
        if timeout_seconds is None:
            return await operation
        try:
            return await run_with_budget(operation, timeout_seconds)
        except asyncio.TimeoutError:
            print('Agent execution budget exhausted; continuing to evaluation', flush=True)
            return TaskStatus.INTERRUPTED
    finally:
        merge_source_policy.reset(merge_token)
        license_task_targets.reset(policy_token)
        stream_output_dir.reset(token)


def main() -> None:
    args = parse_args()

    # consume_task_bundle unlinks the file before TaskRunner can initialize MCP
    # servers, local tools, or the model-backed agent.
    bundle = consume_task_bundle(args.bundle_file)
    from scripts.containerized.agent_permissions import restrict_agent
    restrict_agent(bundle)
    from utils.general.helper import setup_proxy
    from utils.roles.task_agent import TaskStatus
    setup_proxy(args.with_proxy)
    watchdog = AgentCleanupWatchdog()
    token = cleanup_watchdog.set(watchdog)
    try:
        task_status = asyncio.run(
            run_agent_phase(
                bundle,
                debug=args.debug,
                allow_resume=args.allow_resume,
                manual=args.manual,
                timeout_seconds=args.timeout_seconds,
            )
        )
    finally:
        watchdog.cancel()
        cleanup_watchdog.reset(token)

    print(f"Agent phase finished with status: {task_status.value}")
    raise SystemExit(0 if task_status == TaskStatus.SUCCESS else 1)


if __name__ == "__main__":
    main()
