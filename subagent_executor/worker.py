"""Entry point of a detached turn worker: `python -m subagent_executor.worker <exec_id>`."""

import sys

from subagent_executor import executor

if __name__ == "__main__":
    executor.run_worker(sys.argv[1])
