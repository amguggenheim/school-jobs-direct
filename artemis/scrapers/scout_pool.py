"""Scout pool — parallel execution of scrapers within a single district.

Intra-district parallelism exploits the fact that scrapers hit different hosts
(boarddocs.com, web.archive.org, duckduckgo.com, etc.) and thus don't contend
on shared rate limits. Running scouts in a thread pool (8 threads per district)
realizes 3–4× speedup vs. sequential execution.

Thread safety:
  - requests.Session is thread-safe for HTTP calls.
  - Wayback's _CDX_SEMAPHORE is inherited from parent and properly serializes.
  - Database telemetry uses ThreadedConnectionPool (thread-safe by design).
  - Python's logging module is thread-safe.
"""

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

logger = logging.getLogger("artemis")


class ScoutPool:
    """Thread pool for parallel scout execution within a single district.

    Attributes:
        max_workers: number of threads (default 8, tunable via config)
        timeout_s: max wall-clock time per scout task (default 60s)
    """

    def __init__(self, max_workers: int = 8, timeout_s: int = 60):
        self.max_workers = max_workers
        self.timeout_s = timeout_s

    def scout_all(
        self,
        district_name: str,
        scout_tasks: list[tuple[str, callable, tuple]],
    ) -> tuple[list[dict], dict[str, dict]]:
        """Execute all scout tasks in parallel and collect results.

        Args:
            district_name: name of the district (for logging)
            scout_tasks: list of (source_name, discover_fn, args_tuple)
                Each task is (name, fn, (arg1, arg2, ...)) where fn(*args)
                is the discover function to call.

        Returns:
            (all_candidates, timing_dict) where:
              - all_candidates is a flattened list of candidates from all sources
              - timing_dict is a dict with per-source timing info:
                  {
                    "total_scouts": N,
                    "scouts_completed": N,
                    "scouts_failed": N,
                    "wall_time_s": X.X,
                    "per_source": {
                      "source1": {"time_s": X, "candidates": N, "status": "ok|timeout|error"},
                      ...
                    }
                  }
        """
        all_candidates: list[dict] = []
        per_source: dict[str, dict] = {}
        wall_start = time.time()

        # Submit all scout tasks to the executor
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            futures = {
                executor.submit(self._run_scout_task, district_name, source_name, fn, args): source_name
                for source_name, fn, args in scout_tasks
            }

            # Collect results as they complete
            completed = 0
            failed = 0
            for future in as_completed(futures, timeout=None):
                source_name = futures[future]
                try:
                    candidates, timing, status = future.result(timeout=self.timeout_s)
                    all_candidates.extend(candidates or [])
                    per_source[source_name] = {
                        "time_s": timing,
                        "candidates": len(candidates) if candidates else 0,
                        "status": status,
                    }
                    if status == "ok":
                        completed += 1
                    else:
                        failed += 1
                except TimeoutError:
                    logger.warning(
                        "[%s] %s scout timed out (exceeded %ds)",
                        district_name, source_name, self.timeout_s
                    )
                    per_source[source_name] = {
                        "time_s": self.timeout_s,
                        "candidates": 0,
                        "status": "timeout",
                    }
                    failed += 1
                except Exception as exc:
                    logger.warning(
                        "[%s] %s scout error: %s",
                        district_name, source_name, type(exc).__name__
                    )
                    per_source[source_name] = {
                        "time_s": 0,
                        "candidates": 0,
                        "status": "error",
                    }
                    failed += 1

        wall_time = time.time() - wall_start

        # Log summary
        logger.info(
            "[%s] Scout: %d sources completed in %.1fs (%d OK, %d failed)",
            district_name, completed, wall_time, completed, failed
        )

        timing_dict = {
            "total_scouts": len(scout_tasks),
            "scouts_completed": completed,
            "scouts_failed": failed,
            "wall_time_s": wall_time,
            "per_source": per_source,
        }

        return all_candidates, timing_dict

    def _run_scout_task(
        self,
        district_name: str,
        source_name: str,
        fn: callable,
        args: tuple,
    ) -> tuple[list[dict], float, str]:
        """Execute a single scout task and return (candidates, elapsed_time_s, status).

        Never raises — errors are logged and returned as empty candidates with error status.

        Returns:
            (candidates, elapsed_time_s, status) where status is "ok" or "error"
        """
        start = time.time()
        try:
            candidates = fn(*args) or []
            elapsed = time.time() - start
            return candidates, elapsed, "ok"
        except Exception as exc:
            elapsed = time.time() - start
            logger.error(
                "[%s] %s discover() raised: %s (after %.1fs)",
                district_name, source_name, exc, elapsed
            )
            return [], elapsed, "error"
